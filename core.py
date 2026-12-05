"""Credential parsing and durable task state. No browser dependency."""
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

TZ = timezone(timedelta(hours=8))
MAX_ACCOUNTS = 10000
MAX_IMPORT_BYTES = 25_000_000
LABELS = {
    'queued': '等待处理', 'checking': '检查邮箱', 'filling': '填写注册',
    'human': '待人机验证', 'authenticating': '正在认证', 'submitting': '正在提交', 'awaiting_email': '等待激活邮件',
    'activating': '打开激活链接', 'login_check': '验证登录', 'success': '已激活',
    'review': '需要核对', 'failed': '未提交／失败', 'stopped': '已停止',
    'existing': '已有注册记录',
}
MAIL_LABELS = {
    'unknown': '未检查', 'checking': '检查中', 'usable': '可用',
    'unusable': '不可用', 'blocked': '已封禁', 'error': '检查失败',
}
REG_LABELS = {
    'not_started': '未检查', 'form_ready': '未注册', 'captcha': '未注册',
    'submitted': '未检查', 'confirmed': '已注册', 'existing': '已注册',
    'review': '未检查', 'failed': '未检查',
}
ACT_LABELS = {
    'not_started': '无邮件', 'awaiting_email': '无邮件',
    'link_found': '待点击', 'link_opened': '待点击',
    'verified': '已激活', 'activated': '已激活',
    'review': '无邮件', 'failed': '无邮件',
}
LOGIN_LABELS = {
    'unknown': '未检查', 'checking': '待检查', 'success': '登录正常',
    'review': '待检查', 'failed': '待检查',
}
FOLLOWUP_LABELS = {
    'none': '无', 'todo': '待投票', 'done': '已投票', 'skipped': '已跳过',
}


def now():
    return datetime.now(TZ).isoformat(timespec='seconds')


@dataclass(repr=False)
class Account:
    email: str
    password: str
    client_id: str
    token: str

    def import_line(self):
        return '----'.join((self.email, self.password, self.client_id, self.token))


def parse_accounts(text):
    if not isinstance(text, str) or len(text.encode('utf-8')) > MAX_IMPORT_BYTES:
        raise ValueError('导入文本过大，单次上限 25 MB。')
    result, seen, duplicates = [], set(), 0
    for number, line in enumerate(text.lstrip('\ufeff').splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        fields = [part.strip() for part in (line.split('----') if '----' in line else line.split('\t'))]
        if len(fields) != 4 or not all(fields):
            raise ValueError(f'第 {number} 行需要完整的四个字段，使用 ---- 或 Tab 分隔。')
        if not re.fullmatch(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', fields[0]):
            raise ValueError(f'第 {number} 行邮箱格式不正确，请使用纯文本。')
        if any(any(ord(c) < 32 for c in field) for field in fields):
            raise ValueError(f'第 {number} 行含非法控制字符。')
        try:
            UUID(fields[2])
        except ValueError:
            raise ValueError(f'第 {number} 行 Client ID 格式不正确。') from None
        key = fields[0].lower()
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        result.append(Account(*fields))
        if len(result) > MAX_ACCOUNTS:
            raise ValueError(f'单次最多导入 {MAX_ACCOUNTS} 个邮箱。')
    if not result:
        raise ValueError('没有可导入的邮箱。')
    return result, duplicates


def valid_password(value):
    return isinstance(value, str) and 8 <= len(value) <= 128 and all(
        re.search(pattern, value) for pattern in (r'[A-Z]', r'[a-z]', r'[0-9]'))


def valid_link(value):
    if not isinstance(value, str):
        return False
    try:
        p = urlsplit(value)
        return bool(p.scheme == 'https' and p.netloc == 'id.tvb.com'
                    and re.fullmatch(r'/tc/email/verify/[A-Za-z0-9_-]+', p.path)
                    and not p.query and not p.fragment)
    except ValueError:
        return False


def links_in(text):
    return {v for v in re.findall(r'https://[^\s<>"\']+', text) if valid_link(v)}


def new_link(messages, old_links):
    """Return the newest unused TVB verification link in the mailbox."""
    candidates = []
    for index, msg in enumerate(messages):
        if msg.get('subject', '').strip() != 'TVB 會員賬戶確認電郵':
            continue
        try:
            date = datetime.strptime(msg['date'].strip(), '%Y/%m/%d %H:%M').replace(tzinfo=TZ)
        except (KeyError, ValueError, AttributeError):
            date = datetime.min.replace(tzinfo=TZ)
        for link in links_in(msg.get('preview', '')) - old_links:
            candidates.append((date, -index, link))
    if not candidates:
        return None
    newest = max((date, order) for date, order, _ in candidates)
    newest_links = {link for date, order, link in candidates if (date, order) == newest}
    if len(newest_links) > 1:
        raise ValueError('最新邮件中有多个激活链接，需要人工核对。')
    return newest_links.pop()


def csv_cell(value):
    value = str(value or '')
    return "'" + value if value.startswith(('=', '+', '-', '@', '\t', '\r')) else value


class Ledger:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        os.chmod(self.path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA secure_delete=ON')
        self.db.execute('''CREATE TABLE IF NOT EXISTS tasks (
            email TEXT PRIMARY KEY COLLATE NOCASE, status TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '', submitted_at TEXT, updated_at TEXT NOT NULL,
            verified_by TEXT NOT NULL DEFAULT '',
            mail_status TEXT NOT NULL DEFAULT 'unknown',
            registration_status TEXT NOT NULL DEFAULT 'not_started',
            activation_status TEXT NOT NULL DEFAULT 'not_started',
            login_status TEXT NOT NULL DEFAULT 'unknown',
            followup_status TEXT NOT NULL DEFAULT 'none',
            followup_note TEXT NOT NULL DEFAULT '')''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS credentials (
            email TEXT PRIMARY KEY COLLATE NOCASE,
            mail_password TEXT NOT NULL,
            client_id TEXT NOT NULL,
            refresh_token TEXT NOT NULL)''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS operators (
            name TEXT PRIMARY KEY, salt BLOB NOT NULL, password_hash BLOB NOT NULL)''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS operator_sessions (
            token_hash TEXT PRIMARY KEY, name TEXT NOT NULL, expires_at REAL NOT NULL)''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS human_claims (
            claim_id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL COLLATE NOCASE,
            owner TEXT UNIQUE NOT NULL, deadline REAL NOT NULL,
            phase TEXT NOT NULL DEFAULT 'verifying',
            mode TEXT NOT NULL DEFAULT 'browser')''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS manual_completions (
            claim_id TEXT PRIMARY KEY, email TEXT NOT NULL COLLATE NOCASE,
            owner TEXT NOT NULL, completed_at TEXT NOT NULL)''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL COLLATE NOCASE,
            kind TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
            run_after REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            priority INTEGER NOT NULL DEFAULT 2,
            UNIQUE(email,kind))''')
        self.db.execute('CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)')
        self.db.execute('CREATE INDEX IF NOT EXISTS idx_jobs_state_run ON jobs(state,run_after)')
        job_columns = {row['name'] for row in self.db.execute('PRAGMA table_info(jobs)')}
        if 'priority' not in job_columns:
            self.db.execute('ALTER TABLE jobs ADD COLUMN priority INTEGER NOT NULL DEFAULT 2')
        self.db.execute("""UPDATE jobs SET priority=CASE kind
            WHEN 'intake' THEN 0 WHEN 'mail' THEN 1 WHEN 'registration' THEN 2
            WHEN 'activation' THEN 3 WHEN 'login' THEN CASE WHEN priority=2 THEN 2 ELSE 3 END
            ELSE 4 END
            WHERE priority!=CASE kind WHEN 'intake' THEN 0 WHEN 'mail' THEN 1
                WHEN 'registration' THEN 2 WHEN 'activation' THEN 3
                WHEN 'login' THEN CASE WHEN priority=2 THEN 2 ELSE 3 END ELSE 4 END""")
        self.db.execute('CREATE INDEX IF NOT EXISTS idx_jobs_dispatch ON jobs(state,priority,run_after,id)')
        self.db.execute('CREATE INDEX IF NOT EXISTS idx_jobs_activation_tail ON jobs(kind,state,run_after)')
        columns = {row['name'] for row in self.db.execute('PRAGMA table_info(tasks)')}
        migrations = {
            'mail_status': "TEXT NOT NULL DEFAULT 'unknown'",
            'registration_status': "TEXT NOT NULL DEFAULT 'not_started'",
            'activation_status': "TEXT NOT NULL DEFAULT 'not_started'",
            'login_status': "TEXT NOT NULL DEFAULT 'unknown'",
            'followup_status': "TEXT NOT NULL DEFAULT 'none'",
            'followup_note': "TEXT NOT NULL DEFAULT ''",
        }
        for column, definition in migrations.items():
            if column not in columns:
                self.db.execute(f'ALTER TABLE tasks ADD COLUMN {column} {definition}')
        claim_columns = {row['name'] for row in self.db.execute('PRAGMA table_info(human_claims)')}
        if 'mode' not in claim_columns:
            self.db.execute("ALTER TABLE human_claims ADD COLUMN mode TEXT NOT NULL DEFAULT 'browser'")
        self.db.commit()
        # A crash cannot turn a potentially submitted task back into a fresh registration.
        with self.lock, self.db:
            # Browser sessions cannot survive a restart. Manual claims remain owned by their operator.
            self.db.execute("""UPDATE tasks SET status='human', note='认证会话已中断，请重新领取。'
                WHERE status='authenticating' AND submitted_at IS NULL AND
                email NOT IN (SELECT email FROM human_claims WHERE mode='manual')""")
            self.db.execute("DELETE FROM human_claims WHERE mode='browser'")
            self.db.execute("UPDATE jobs SET state='queued' WHERE state='running' AND kind='intake'")
            self.db.execute("UPDATE jobs SET state='review' WHERE state='running' AND kind!='intake'")
            self.db.execute("""UPDATE tasks SET login_status='review',
                note='上次登录检查中断；可重新提交检查。',updated_at=?
                WHERE login_status='checking'""", (now(),))
            self.db.execute("UPDATE tasks SET status='review', note='上次操作中断；先核对网站，未自动重试。' WHERE status IN ('submitting','activating','login_check')")
            self.db.execute("UPDATE tasks SET status='review', note='上次继续激活时中断；保留原提交时间，未重新注册。' WHERE status IN ('checking','filling','human') AND submitted_at IS NOT NULL")
            self.db.execute("UPDATE tasks SET status='queued', note='可重新检查邮箱。' WHERE status IN ('checking','filling') AND submitted_at IS NULL")
            # Backfill lifecycle columns for v2 databases created before lifecycle tracking.
            self.db.execute("UPDATE tasks SET registration_status='submitted' WHERE submitted_at IS NOT NULL AND registration_status='not_started'")
            self.db.execute("UPDATE tasks SET registration_status='existing' WHERE status='existing' AND registration_status='not_started'")
            self.db.execute("UPDATE tasks SET activation_status='awaiting_email' WHERE status='awaiting_email' AND activation_status='not_started'")
            self.db.execute("UPDATE tasks SET activation_status='review' WHERE status='review' AND activation_status='not_started'")
            self.db.execute("UPDATE tasks SET activation_status='verified', followup_status='todo' WHERE status='success' AND activation_status NOT IN ('activated','verified')")
            self.db.execute("UPDATE tasks SET login_status='success' WHERE activation_status='verified' AND login_status='unknown'")
            # A submission claim alone does not prove the site accepted registration.
            self.db.execute("""UPDATE tasks SET registration_status='confirmed'
                WHERE registration_status='submitted' AND
                (status IN ('awaiting_email','success')
                 OR activation_status IN ('activated','verified'))""")
            # Resume checks that an older release stopped solely because of its activation age limit.
            old_opened_note = '已发现激活邮件，但未能确认激活；请人工核对，避免重复注册。'
            self.db.execute("""UPDATE tasks SET status='awaiting_email',
                activation_status=CASE WHEN note=? THEN 'link_opened' ELSE 'awaiting_email' END,
                note='已取消激活总时限；后台继续检查。',updated_at=?
                WHERE status='review' AND registration_status='confirmed'
                  AND activation_status='review' AND submitted_at IS NOT NULL
                  AND note IN (?,?,?)""",
                (old_opened_note, now(),
                 '等待激活邮件超时；保留注册提交记录，请核对邮件或 TVB 页面。',
                 old_opened_note, '验证邮件已超过 72 小时，请在 TVB 页面人工处理。'))
            self.db.execute("""INSERT INTO jobs(email,kind,state,run_after,priority)
                SELECT email,'activation','queued',?,3 FROM tasks
                WHERE status='awaiting_email' AND registration_status='confirmed'
                  AND activation_status IN ('awaiting_email','link_found','link_opened') AND submitted_at IS NOT NULL
                ON CONFLICT(email,kind) DO UPDATE SET state='queued',run_after=excluded.run_after,
                    priority=excluded.priority
                WHERE jobs.state IN ('done','review')""",
                (time.time(),))

    def add(self, accounts):
        with self.lock, self.db:
            before = self.db.total_changes
            self.db.executemany('INSERT OR IGNORE INTO tasks(email,status,updated_at) VALUES(?,?,?)',
                                [(a.email, 'queued', now()) for a in accounts])
            return self.db.total_changes - before

    def import_accounts(self, accounts):
        """Save queue entries and credentials together; an existing email updates its credentials."""
        with self.lock, self.db:
            cursor = self.db.executemany(
                'INSERT OR IGNORE INTO tasks(email,status,updated_at) VALUES(?,?,?)',
                [(a.email, 'queued', now()) for a in accounts])
            added = cursor.rowcount
            self.db.executemany('''INSERT INTO credentials(email,mail_password,client_id,refresh_token)
                VALUES(?,?,?,?) ON CONFLICT(email) DO UPDATE SET
                mail_password=excluded.mail_password, client_id=excluded.client_id,
                refresh_token=excluded.refresh_token''',
                [(a.email, a.password, a.client_id, a.token) for a in accounts])
            return added

    def load_accounts(self):
        with self.lock:
            return [Account(row['email'], row['mail_password'], row['client_id'], row['refresh_token'])
                    for row in self.db.execute('SELECT * FROM credentials')]

    def clear_accounts(self):
        with self.lock:
            with self.db:
                self.db.execute('DELETE FROM credentials')
            self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            self.db.execute('VACUUM')
            self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')

    def seed_previous(self, csv_path):
        if not Path(csv_path).exists():
            return
        with Path(csv_path).open(encoding='utf-8-sig', newline='') as f:
            records = list(csv.DictReader(f))
        with self.lock, self.db:
            for r in records:
                if r.get('status') in ('awaiting_activation', 'existing_registration_review'):
                    # Earlier tests have no exact submission timestamp, so never infer one.
                    self.db.execute('''INSERT OR IGNORE INTO tasks
                        (email,status,note,submitted_at,updated_at,verified_by,mail_status,
                         registration_status,activation_status,followup_status,followup_note)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?)''', (
                        r['email'], 'existing', r['note'], None, now(), '', 'unknown',
                        'existing', 'review', 'none', ''))

    def rows(self):
        with self.lock:
            return [dict(r) for r in self.db.execute('SELECT rowid AS number,* FROM tasks ORDER BY rowid')]

    def get(self, email):
        with self.lock:
            r = self.db.execute('SELECT rowid AS number,* FROM tasks WHERE email=?', (email,)).fetchone()
            return dict(r) if r else None

    def set(self, email, status, note='', submitted_at=None, verified_by=''):
        if status not in LABELS:
            raise ValueError('未知任务状态。')
        with self.lock, self.db:
            self.db.execute('''UPDATE tasks SET status=?, note=?, updated_at=?,
                submitted_at=COALESCE(?, submitted_at), verified_by=? WHERE email=?''',
                (status, note, now(), submitted_at, verified_by, email))

    def note(self, email, note):
        with self.lock, self.db:
            self.db.execute('UPDATE tasks SET note=?, updated_at=? WHERE email=?', (note, now(), email))

    def progress(self, email, mail=None, registration=None, activation=None, login=None):
        if mail is not None and mail not in MAIL_LABELS:
            raise ValueError('未知邮箱状态。')
        if registration is not None and registration not in REG_LABELS:
            raise ValueError('未知注册状态。')
        if activation is not None and activation not in ACT_LABELS:
            raise ValueError('未知激活状态。')
        if login is not None and login not in LOGIN_LABELS:
            raise ValueError('未知登录状态。')
        fields, values = [], []
        for column, value in (('mail_status', mail), ('registration_status', registration),
                              ('activation_status', activation), ('login_status', login)):
            if value is not None:
                fields.append(column + '=?')
                values.append(value)
        if not fields:
            return
        with self.lock, self.db:
            self.db.execute(f"UPDATE tasks SET {', '.join(fields)}, updated_at=? WHERE email=?",
                            (*values, now(), email))

    def set_followup(self, emails, status, note=''):
        if status not in FOLLOWUP_LABELS:
            raise ValueError('未知投票任务状态。')
        note = str(note or '').strip()
        if len(note) > 500:
            raise ValueError('投票备注最多 500 字。')
        normalized = [str(email).strip().lower() for email in emails if str(email).strip()]
        if not normalized or len(normalized) > MAX_ACCOUNTS:
            raise ValueError('请选择 1–10,000 个账号。')
        with self.lock, self.db:
            eligible = set()
            for start in range(0, len(normalized), 500):
                batch = normalized[start:start+500]
                placeholders = ','.join('?' for _ in batch)
                eligible.update(row['email'].lower() for row in self.db.execute(
                    f"SELECT email FROM tasks WHERE lower(email) IN ({placeholders}) AND activation_status IN ('activated','verified')",
                    batch))
            if len(eligible) != len(set(normalized)):
                raise ValueError('只有已激活的账号可以设置投票任务。')
            stamp = now()
            for start in range(0, len(normalized), 500):
                batch = normalized[start:start+500]
                placeholders = ','.join('?' for _ in batch)
                self.db.execute(
                    f"UPDATE tasks SET followup_status=?, followup_note=?, updated_at=? WHERE lower(email) IN ({placeholders})",
                    (status, note, stamp, *batch))
            return len(eligible)

    def confirm_manual_activation(self, emails):
        """Record an explicit user confirmation and cancel pending activation checks."""
        if not isinstance(emails, list) or not emails or len(emails) > MAX_ACCOUNTS or not all(
                isinstance(email, str) and email.strip() for email in emails):
            raise ValueError('请选择需要确认激活的邮箱。')
        normalized = list(dict.fromkeys(email.strip().lower() for email in emails))
        with self.lock, self.db:
            rows = []
            for email in normalized:
                row = self.db.execute('''SELECT email,registration_status,activation_status,submitted_at
                    FROM tasks WHERE email=?''', (email,)).fetchone()
                if not row:
                    raise ValueError('账号不存在。')
                completed_at = None
                has_opened_link = (bool(row['submitted_at'])
                                   and row['activation_status'] in ('link_found', 'link_opened'))
                if ((row['registration_status'] != 'confirmed' or not row['submitted_at'])
                        and not has_opened_link):
                    completion = self.db.execute('''SELECT completed_at FROM manual_completions
                        WHERE email=? ORDER BY completed_at DESC LIMIT 1''', (email,)).fetchone()
                    if not completion:
                        raise ValueError('只能确认已提交并完成注册的账号。')
                    completed_at = completion['completed_at']
                if self.db.execute('SELECT 1 FROM human_claims WHERE email=?', (email,)).fetchone():
                    raise ValueError('该账号正在由成员处理，请稍后再确认。')
                if self.db.execute("SELECT 1 FROM jobs WHERE email=? AND kind='activation' AND state='running'",
                                   (email,)).fetchone():
                    raise ValueError('该账号正在检查激活，请稍后再确认。')
                rows.append((row, completed_at))
            stamp = now()
            count = 0
            for row, completed_at in rows:
                if row['activation_status'] in ('activated', 'verified'):
                    continue
                self.db.execute('''UPDATE tasks SET status='success',activation_status='activated',
                    registration_status='confirmed',submitted_at=COALESCE(submitted_at,?),
                    verified_by='user',followup_status=CASE WHEN followup_status='none' THEN 'todo'
                    ELSE followup_status END,note='用户确认账号已激活。',updated_at=? WHERE email=?''',
                    (completed_at, stamp, row['email']))
                self.db.execute("UPDATE jobs SET state='done' WHERE email=? AND kind='activation' AND state IN ('queued','review')",
                                (row['email'],))
                self.db.execute("""INSERT INTO jobs(email,kind,state,run_after,priority)
                    VALUES(?,'login','queued',?,2)
                    ON CONFLICT(email,kind) DO UPDATE SET state='queued',run_after=excluded.run_after,
                        priority=2,attempts=0 WHERE jobs.state!='running'""",
                    (row['email'], time.time() - 1))
                count += 1
            return count

    def ensure_activated_status(self, email):
        """Keep the overall task and vote state aligned with confirmed activation."""
        with self.lock, self.db:
            self.db.execute('''UPDATE tasks SET status='success',registration_status='confirmed',
                followup_status=CASE WHEN followup_status='none' THEN 'todo' ELSE followup_status END,
                updated_at=? WHERE email=? AND activation_status IN ('activated','verified')''',
                (now(), email))

    def claim_submission(self, email):
        """Persist intent before the single click, even if the process then crashes."""
        stamp = now()
        with self.lock, self.db:
            cur = self.db.execute('''UPDATE tasks SET status='submitting',
                note='已记录提交意图；结果不明时禁止自动重试。', submitted_at=?, updated_at=?
                WHERE email=? AND submitted_at IS NULL AND status IN ('filling','human')''',
                (stamp, stamp, email))
            if cur.rowcount != 1:
                raise ValueError('已有提交记录，未重复提交。')
        return stamp

    def add_operator(self, name, password):
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{2,32}', name):
            raise ValueError('成员名称须为 2–32 位字母、数字、下划线或连字符。')
        if not isinstance(password, str) or not password:
            raise ValueError('成员密码不能为空。')
        salt = os.urandom(16)
        digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 260_000)
        with self.lock, self.db:
            self.db.execute('''INSERT INTO operators(name,salt,password_hash) VALUES(?,?,?)
                ON CONFLICT(name) DO UPDATE SET salt=excluded.salt,password_hash=excluded.password_hash''',
                (name, salt, digest))
            self.db.execute('DELETE FROM operator_sessions WHERE name=?', (name,))

    def login_operator(self, name, password):
        if not isinstance(name, str) or not isinstance(password, str):
            return None
        with self.lock:
            row = self.db.execute('SELECT salt,password_hash FROM operators WHERE name=?', (name,)).fetchone()
        if not row:
            return None
        digest = hashlib.pbkdf2_hmac('sha256', password.encode(), row['salt'], 260_000)
        if not hmac.compare_digest(digest, row['password_hash']):
            return None
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        with self.lock, self.db:
            self.db.execute('INSERT INTO operator_sessions VALUES(?,?,?)',
                            (token_hash, name, time.time() + 12 * 3600))
        return token

    def operator_for_token(self, token):
        if not token or len(token) > 200:
            return None
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            row = self.db.execute('SELECT name FROM operator_sessions WHERE token_hash=? AND expires_at>?',
                                  (token_hash, time.time())).fetchone()
        return row['name'] if row else None

    def logout_operator(self, token):
        if token:
            with self.lock, self.db:
                self.db.execute('DELETE FROM operator_sessions WHERE token_hash=?',
                                (hashlib.sha256(token.encode()).hexdigest(),))

    def operator_stats(self):
        with self.lock, self.db:
            self._expire_claims_locked()
            return [dict(row) for row in self.db.execute('''SELECT o.name,
                COUNT(DISTINCT m.email) AS completed,
                MAX(h.email) AS active_email,MAX(t.rowid) AS active_number
                FROM operators o
                LEFT JOIN manual_completions m ON m.owner=o.name
                LEFT JOIN human_claims h ON h.owner=o.name AND h.mode='manual'
                LEFT JOIN tasks t ON t.email=h.email
                GROUP BY o.name ORDER BY o.name''')]

    def member_stats(self, name):
        with self.lock, self.db:
            self._expire_claims_locked()
            completed = self.db.execute(
                'SELECT COUNT(DISTINCT email) FROM manual_completions WHERE owner=?', (name,)).fetchone()[0]
            pending = self.db.execute('''SELECT COUNT(*) FROM tasks t
                JOIN credentials c ON c.email=t.email
                WHERE t.status='human' AND t.submitted_at IS NULL''').fetchone()[0]
            return {'completed': completed, 'pending': pending}

    def _expire_claims_locked(self):
        expired = [row['claim_id'] for row in self.db.execute(
            "SELECT claim_id FROM human_claims WHERE phase='verifying' AND deadline<=?", (time.time(),))]
        if expired:
            self.db.execute('''UPDATE tasks SET status='human', note='认证超过 5 分钟，请重新领取。', updated_at=?
                WHERE status='authenticating' AND submitted_at IS NULL AND
                email IN (SELECT email FROM human_claims WHERE phase='verifying' AND deadline<=?)''',
                (now(), time.time()))
            self.db.execute("DELETE FROM human_claims WHERE phase='verifying' AND deadline<=?", (time.time(),))
        return expired

    def expire_claims(self):
        with self.lock, self.db:
            return self._expire_claims_locked()

    def human_candidates(self):
        with self.lock:
            return [dict(row) for row in self.db.execute('''SELECT t.rowid AS number,t.email
                FROM tasks t JOIN credentials c ON c.email=t.email
                WHERE t.status='human' AND t.submitted_at IS NULL
                ORDER BY t.rowid LIMIT 200''')]

    def claim_next_human(self, owner, email=None, mode='browser'):
        if mode not in ('browser', 'manual'):
            raise ValueError('未知认证方式。')
        with self.lock, self.db:
            self._expire_claims_locked()
            active = self.db.execute('SELECT * FROM human_claims WHERE owner=?', (owner,)).fetchone()
            if active:
                if active['mode'] != mode:
                    raise ValueError('请先完成当前方式领取的认证任务。')
                if email and active['email'].lower() != email.lower():
                    raise ValueError('请先完成或放回当前认证任务。')
                return dict(active)
            row = self.db.execute('''SELECT t.email FROM tasks t JOIN credentials c ON c.email=t.email
                WHERE t.status='human' AND t.submitted_at IS NULL
                AND (? IS NULL OR t.email=? COLLATE NOCASE)
                ORDER BY t.rowid LIMIT 1''', (email, email)).fetchone()
            if not row:
                if email:
                    raise ValueError('该账号已被领取或不再需要人工验证。')
                return None
            claim_id = secrets.token_urlsafe(24)
            deadline = time.time() + (1800 if mode == 'manual' else 300)
            self.db.execute('INSERT INTO human_claims(claim_id,email,owner,deadline,mode) VALUES(?,?,?,?,?)',
                            (claim_id, row['email'], owner, deadline, mode))
            note = '操作员正在自己设备上提交注册。' if mode == 'manual' else '正在人工认证。'
            self.db.execute("UPDATE tasks SET status='authenticating', note=?, updated_at=? WHERE email=?",
                            (note, now(), row['email']))
            return {'claim_id': claim_id, 'email': row['email'], 'owner': owner,
                    'deadline': deadline, 'phase': 'verifying', 'mode': mode}

    def human_claim(self, owner, claim_id=None, mode='browser'):
        with self.lock, self.db:
            self._expire_claims_locked()
            query = 'SELECT * FROM human_claims WHERE owner=? AND mode=?'
            params = (owner, mode)
            if claim_id:
                query += ' AND claim_id=?'
                params = (owner, mode, claim_id)
            row = self.db.execute(query, params).fetchone()
            return dict(row) if row else None

    def release_human_claim(self, owner, claim_id, note='已放回待认证队列。', mode='browser'):
        with self.lock, self.db:
            row = self.db.execute('SELECT * FROM human_claims WHERE owner=? AND claim_id=? AND mode=?',
                                  (owner, claim_id, mode)).fetchone()
            if not row or row['phase'] != 'verifying':
                return False
            self.db.execute("UPDATE tasks SET status='human', note=?, updated_at=? WHERE email=? AND submitted_at IS NULL",
                            (note, now(), row['email']))
            self.db.execute('DELETE FROM human_claims WHERE claim_id=?', (claim_id,))
            return True

    def claim_human_submission(self, owner, claim_id):
        with self.lock, self.db:
            row = self.db.execute('''SELECT * FROM human_claims WHERE owner=? AND claim_id=?
                AND mode='browser' AND phase='verifying' AND deadline>?''',
                (owner, claim_id, time.time())).fetchone()
            if not row:
                raise ValueError('认证已超时或已被领取。')
            stamp = now()
            updated = self.db.execute('''UPDATE tasks SET status='submitting',
                note='已记录提交意图；结果不明时禁止自动重试。', submitted_at=?, updated_at=?
                WHERE email=? AND status='authenticating' AND submitted_at IS NULL''',
                (stamp, stamp, row['email']))
            if updated.rowcount != 1:
                raise ValueError('已有提交记录，未重复提交。')
            self.db.execute("UPDATE human_claims SET phase='submitting' WHERE claim_id=?", (claim_id,))
            return row['email']

    def finish_human_claim(self, owner, claim_id):
        with self.lock, self.db:
            self.db.execute('DELETE FROM human_claims WHERE owner=? AND claim_id=?', (owner, claim_id))

    def complete_human_registration(self, owner, claim_id):
        """Commit accepted submission and its activation job together."""
        with self.lock, self.db:
            row = self.db.execute("SELECT email FROM human_claims WHERE owner=? AND claim_id=? AND mode='browser' AND phase='submitting'",
                                  (owner, claim_id)).fetchone()
            if not row:
                raise ValueError('注册提交记录不匹配。')
            email = row['email']
            updated = self.db.execute('''UPDATE tasks SET status='awaiting_email',registration_status='confirmed',
                activation_status='awaiting_email',note='注册页面已确认提交；激活检查已加入后台队列。',updated_at=?
                WHERE email=? AND status='submitting' AND submitted_at IS NOT NULL''', (now(), email))
            if updated.rowcount != 1:
                raise ValueError('注册提交状态不匹配。')
            self.db.execute('''INSERT INTO jobs(email,kind,state,run_after,priority)
                VALUES(?,'activation','queued',?,3)
                ON CONFLICT(email,kind) DO UPDATE SET state='queued',run_after=excluded.run_after,
                    priority=excluded.priority''',
                (email, self._activation_tail_locked()))
            self.db.execute('DELETE FROM human_claims WHERE claim_id=?', (claim_id,))
            return email

    def complete_manual_human(self, owner, claim_id):
        """Record an operator-confirmed registration and queue activation atomically."""
        with self.lock, self.db:
            self._expire_claims_locked()
            done = self.db.execute('SELECT email FROM manual_completions WHERE owner=? AND claim_id=?',
                                   (owner, claim_id)).fetchone()
            if done:
                return {'email': done['email'], 'already_completed': True}
            claim = self.db.execute('''SELECT email FROM human_claims WHERE owner=? AND claim_id=?
                AND mode='manual' AND phase='verifying' AND deadline>?''',
                (owner, claim_id, time.time())).fetchone()
            if not claim:
                raise ValueError('任务已过期或不属于当前操作员，请返回页面重新领取。')
            email, stamp = claim['email'], now()
            updated = self.db.execute('''UPDATE tasks SET status='awaiting_email',
                registration_status='confirmed', activation_status='awaiting_email',
                note=?, submitted_at=?, updated_at=?
                WHERE email=? AND status='authenticating' AND submitted_at IS NULL''',
                (f'LKS 董事会成员 {owner} 已确认在自己浏览器提交注册申请；正在检查激活邮件。',
                 stamp, stamp, email))
            if updated.rowcount != 1:
                raise ValueError('此账号已有提交记录，未重复注册。')
            self.db.execute('''INSERT INTO jobs(email,kind,state,run_after,priority)
                VALUES(?,'activation','queued',?,3)
                ON CONFLICT(email,kind) DO UPDATE SET state='queued',run_after=excluded.run_after,
                    priority=excluded.priority''',
                (email, self._activation_tail_locked()))
            self.db.execute('INSERT INTO manual_completions(claim_id,email,owner,completed_at) VALUES(?,?,?,?)',
                            (claim_id, email, owner, stamp))
            self.db.execute('DELETE FROM human_claims WHERE claim_id=?', (claim_id,))
            return {'email': email, 'already_completed': False}

    def _activation_tail_locked(self):
        tail = self.db.execute("""SELECT MAX(run_after) FROM jobs
            WHERE kind='activation' AND state='queued'""").fetchone()[0]
        return max(time.time(), tail or 0) + .00001

    def rebuild_activation_queue(self):
        """Queue registered accounts in task-number order with prior login checks interleaved."""
        with self.lock, self.db:
            rows = self.db.execute("""SELECT email FROM tasks
                WHERE registration_status IN ('confirmed','existing')
                  AND activation_status NOT IN ('activated','verified')
                  AND mail_status='usable'
                ORDER BY rowid""").fetchall()
            stamp = time.time()
            self.db.executemany("""INSERT INTO jobs(email,kind,state,run_after,priority)
                VALUES(?,'activation','queued',?,3)
                ON CONFLICT(email,kind) DO UPDATE SET state='queued',run_after=excluded.run_after,
                    priority=3,attempts=0 WHERE jobs.state!='running'""",
                ((row['email'], stamp + index * .00001) for index, row in enumerate(rows)))
            login_rows = self.db.execute("""SELECT email FROM tasks
                WHERE registration_status='confirmed'
                  AND activation_status IN ('activated','verified')
                  AND login_status!='success' AND mail_status='usable'
                ORDER BY rowid""").fetchall()
            spread = len(rows) / (len(login_rows) + 1) if rows else 1
            self.db.executemany("""INSERT INTO jobs(email,kind,state,run_after,priority)
                VALUES(?,'login','queued',?,3)
                ON CONFLICT(email,kind) DO UPDATE SET state='queued',
                    run_after=CASE WHEN jobs.priority=2 THEN jobs.run_after ELSE excluded.run_after END,
                    priority=CASE WHEN jobs.priority=2 THEN 2 ELSE 3 END,attempts=0
                WHERE jobs.state!='running'""",
                ((row['email'], stamp + (index * spread + .5) * .00001)
                 for index, row in enumerate(login_rows)))
            self.db.execute("""UPDATE tasks SET status='awaiting_email',
                activation_status='awaiting_email',updated_at=?
                WHERE registration_status IN ('confirmed','existing')
                  AND activation_status IN ('not_started','review','failed')
                  AND mail_status='usable'""", (now(),))
            return {'activation': len(rows), 'login': len(login_rows)}

    def enqueue_job(self, email, kind, delay=0):
        if kind not in ('activation', 'mail', 'registration', 'login'):
            raise ValueError('未知后台任务。')
        with self.lock, self.db:
            priority = {'mail':1, 'registration':2, 'activation':3, 'login':3}[kind]
            run_after = (max(self._activation_tail_locked(), time.time() + delay)
                         if kind == 'activation' else time.time() + delay)
            self.db.execute('''INSERT INTO jobs(email,kind,state,run_after,priority) VALUES(?,?,'queued',?,?)
                ON CONFLICT(email,kind) DO UPDATE SET state='queued',run_after=excluded.run_after,
                    priority=excluded.priority,attempts=0
                WHERE jobs.state IN ('done','review','queued')''',
                (email, kind, run_after, priority))

    def enqueue_login_followup(self, email):
        """Place a confirmed activation's login check before the next activation."""
        with self.lock, self.db:
            self.db.execute("""INSERT INTO jobs(email,kind,state,run_after,priority)
                VALUES(?,'login','queued',?,2)
                ON CONFLICT(email,kind) DO UPDATE SET state='queued',run_after=excluded.run_after,
                    priority=2,attempts=0 WHERE jobs.state!='running'""",
                (email, time.time()))

    def enqueue_intake_batch(self, emails):
        stamp = time.time()
        with self.lock, self.db:
            self.db.executemany('''INSERT INTO jobs(email,kind,state,run_after,priority)
                VALUES(?,'intake','queued',?,0)
                ON CONFLICT(email,kind) DO UPDATE SET state='queued',run_after=excluded.run_after,
                    priority=0,attempts=0 WHERE jobs.state IN ('done','review','queued')''',
                ((email, stamp) for email in emails))

    def cancel_queued_intake(self):
        with self.lock, self.db:
            return self.db.execute("DELETE FROM jobs WHERE kind='intake' AND state='queued'").rowcount

    def defer_queued_intake(self, delay):
        until = time.time() + delay
        with self.lock, self.db:
            return self.db.execute("""UPDATE jobs SET run_after=?
                WHERE kind='intake' AND state='queued'""", (until,)).rowcount

    def has_active_intake(self):
        with self.lock:
            return bool(self.db.execute("SELECT 1 FROM jobs WHERE kind='intake' AND state IN ('queued','running') LIMIT 1").fetchone())

    def next_intake_run_after(self):
        with self.lock:
            return self.db.execute("""SELECT MIN(run_after) FROM jobs
                WHERE kind='intake' AND state='queued'""").fetchone()[0]

    def pop_job(self, intake_only=False):
        with self.lock, self.db:
            row = self.db.execute("""SELECT j.* FROM jobs j
                WHERE j.state='queued' AND j.run_after<=? AND (?=0 OR j.kind='intake')
                  AND NOT EXISTS (SELECT 1 FROM jobs active
                      WHERE active.email=j.email AND active.state='running')
                ORDER BY j.priority,j.run_after,j.id LIMIT 1""",
                                  (time.time(), int(intake_only))).fetchone()
            if not row:
                return None
            self.db.execute("UPDATE jobs SET state='running',attempts=attempts+1 WHERE id=?", (row['id'],))
            return dict(row)

    def finish_job(self, job_id, state='done', delay=0):
        if state not in ('done','review','queued'):
            raise ValueError('未知后台任务状态。')
        with self.lock, self.db:
            self.db.execute('UPDATE jobs SET state=?,run_after=? WHERE id=?',
                            (state, time.time()+delay, job_id))

    def discard_job(self, job_id):
        """Remove a check whose saved prerequisite state is incomplete."""
        with self.lock, self.db:
            self.db.execute('DELETE FROM jobs WHERE id=?', (job_id,))

    def job_counts(self):
        with self.lock:
            return {r['state']:r['count'] for r in self.db.execute(
                'SELECT state,COUNT(*) AS count FROM jobs GROUP BY state')}

    def queue_snapshot(self, limit=24):
        """Small live queue view with stable task numbers and full counts."""
        with self.lock, self.db:
            self._expire_claims_locked()
            running = [dict(row) for row in self.db.execute('''SELECT t.rowid AS number,j.email,j.kind,j.state,
                t.activation_status,
                NULL AS owner,'background' AS mode FROM jobs j JOIN tasks t ON t.email=j.email
                WHERE j.state='running' ORDER BY j.id''')]
            running += [dict(row) for row in self.db.execute('''SELECT t.rowid AS number,h.email,
                'registration' AS kind,'running' AS state,h.owner,h.mode
                FROM human_claims h JOIN tasks t ON t.email=h.email ORDER BY h.deadline''')]
            waiting_count = self.db.execute("SELECT COUNT(*) FROM jobs WHERE state='queued'").fetchone()[0]
            waiting = [dict(row) for row in self.db.execute('''SELECT t.rowid AS number,j.email,j.kind,j.state,
                t.activation_status,
                j.run_after,NULL AS owner,'background' AS mode FROM jobs j JOIN tasks t ON t.email=j.email
                WHERE j.state='queued' ORDER BY CASE WHEN j.kind='intake' THEN -1
                    WHEN j.run_after<=? THEN 0 ELSE 1 END,
                    j.priority,j.run_after,j.id LIMIT ?''', (time.time(), limit))]
            recent_login = [dict(row) for row in self.db.execute('''SELECT t.rowid AS number,
                j.email,j.state,j.run_after AS finished_at,t.login_status,t.note
                FROM jobs j JOIN tasks t ON t.email=j.email
                WHERE j.kind='login' AND j.state IN ('done','review')
                ORDER BY j.run_after DESC LIMIT 8''')]
            return {'running': running, 'waiting': waiting,
                    'running_count': len(running), 'waiting_count': waiting_count,
                    'recent_login': recent_login}

    def export_csv(self):
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(['邮箱', '总状态', '邮箱状态', '注册状态', '激活状态', '登录状态',
                         '投票任务', '投票备注', '说明', '提交时间', '更新时间', '验证方式'])
        for r in self.rows():
            writer.writerow([csv_cell(v) for v in (
                r['email'], LABELS[r['status']], MAIL_LABELS[r['mail_status']],
                REG_LABELS[r['registration_status']], ACT_LABELS[r['activation_status']],
                LOGIN_LABELS[r['login_status']],
                FOLLOWUP_LABELS[r['followup_status']], r['followup_note'], r['note'],
                r['submitted_at'], r['updated_at'], r['verified_by'])])
        return '\ufeff' + out.getvalue()

    def close(self):
        with self.lock:
            self.db.close()
