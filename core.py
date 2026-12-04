"""Credential parsing and durable task state. No browser dependency."""
import csv
import io
import json
import os
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

TZ = timezone(timedelta(hours=8))
MAX_ACCOUNTS = 5000
LABELS = {
    'queued': '等待处理', 'checking': '检查邮箱', 'filling': '填写注册',
    'human': '等待人机验证', 'submitting': '正在提交', 'awaiting_email': '等待激活邮件',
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
    'not_started': '未检查', 'awaiting_email': '未激活', 'link_opened': '未激活',
    'verified': '已激活', 'activated': '已激活', 'review': '未检查', 'failed': '未检查',
}
LOGIN_LABELS = {
    'unknown': '未检查', 'checking': '待检查', 'success': '登录正常',
    'review': '待检查', 'failed': '待检查',
}
FOLLOWUP_LABELS = {
    'none': '无', 'todo': '待人工处理', 'done': '人工已完成', 'skipped': '已跳过',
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
    if not isinstance(text, str) or len(text.encode('utf-8')) > 12_000_000:
        raise ValueError('导入文本过大，单次上限 12 MB。')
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


def new_link(messages, old_links, submitted_at, clock=None):
    """Require the right subject, a submission-relative date and an exact allowed URL."""
    clock = clock or datetime.now(TZ)
    start = datetime.fromisoformat(submitted_at)
    if start.tzinfo is None:
        raise ValueError('提交时间缺少时区，需要人工核对。')
    if clock - start > timedelta(hours=72):
        raise ValueError('验证邮件已超过 72 小时，请在 TVB 页面人工处理。')
    candidates = set()
    for msg in messages:
        if msg.get('subject', '').strip() != 'TVB 會員賬戶確認電郵':
            continue
        try:
            date = datetime.strptime(msg['date'].strip(), '%Y/%m/%d %H:%M').replace(tzinfo=TZ)
        except (KeyError, ValueError):
            continue
        if start - timedelta(minutes=2) <= date <= clock + timedelta(minutes=2):
            candidates |= links_in(msg.get('preview', '')) - old_links
    if len(candidates) > 1:
        raise ValueError('找到多个新激活链接，需要人工核对。')
    return next(iter(candidates), None)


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
        self.db.commit()
        # A crash cannot turn a potentially submitted task back into a fresh registration.
        with self.lock, self.db:
            self.db.execute("UPDATE tasks SET status='review', note='上次操作中断；先核对网站，未自动重试。' WHERE status IN ('submitting','activating','login_check')")
            self.db.execute("UPDATE tasks SET status='review', note='上次继续激活时中断；保留原提交时间，未重新注册。' WHERE status IN ('checking','filling','human') AND submitted_at IS NOT NULL")
            self.db.execute("UPDATE tasks SET status='queued', note='可重新检查邮箱。' WHERE status IN ('checking','filling','human') AND submitted_at IS NULL")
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
            return [dict(r) for r in self.db.execute('SELECT * FROM tasks ORDER BY rowid')]

    def get(self, email):
        with self.lock:
            r = self.db.execute('SELECT * FROM tasks WHERE email=?', (email,)).fetchone()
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
            raise ValueError('未知后续任务状态。')
        note = str(note or '').strip()
        if len(note) > 500:
            raise ValueError('后续任务备注最多 500 字。')
        normalized = [str(email).strip().lower() for email in emails if str(email).strip()]
        if not normalized or len(normalized) > MAX_ACCOUNTS:
            raise ValueError('请选择 1–5,000 个账号。')
        with self.lock, self.db:
            placeholders = ','.join('?' for _ in normalized)
            eligible = {row['email'].lower() for row in self.db.execute(
                f"SELECT email FROM tasks WHERE lower(email) IN ({placeholders}) AND activation_status IN ('activated','verified')",
                normalized)}
            if len(eligible) != len(set(normalized)):
                raise ValueError('只有已激活的账号可以设置后续人工任务。')
            self.db.execute(
                f"UPDATE tasks SET followup_status=?, followup_note=?, updated_at=? WHERE lower(email) IN ({placeholders})",
                (status, note, now(), *normalized))
        return len(eligible)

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

    def export_csv(self):
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(['邮箱', '总状态', '邮箱状态', '注册状态', '激活状态', '登录状态',
                         '后续人工任务', '后续任务备注', '说明', '提交时间', '更新时间', '验证方式'])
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
