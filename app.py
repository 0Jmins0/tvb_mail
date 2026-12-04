#!/usr/bin/env python3
"""Loopback-only dashboard for the registration queue."""
import argparse
import hmac
import json
import os
import secrets
import subprocess
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from automation import BrowserRuntime, Control, DemoRuntime, Engine, MAIL_URL, TaskIssue
from link_import import fetch_delivery_text, valid_delivery_link
from core import (ACT_LABELS, FOLLOWUP_LABELS, LABELS, LOGIN_LABELS, MAIL_LABELS, REG_LABELS,
                  Ledger, now, parse_accounts)

ROOT = Path(__file__).resolve().parent
TVB_PASSWORD = 'Chilam0827'


class Service:
    def __init__(self, ledger, demo=False):
        self.ledger, self.demo = ledger, demo
        self.lock = threading.RLock()
        self.credentials = {a.email.lower(): a for a in ledger.load_accounts()}
        self.events = []
        self.worker, self.engine = None, None
        self.worker_active = False
        self.pending_human = []
        self.base_operation = None
        self.dashboard_url = None
        self.cdp_endpoint = None
        self.operation = None
        self.importing = False
        self.mail_opening = False

    def running(self):
        return self.worker_active

    def launch_worker(self, engine, operation, work):
        """Call with self.lock held; one worker owns all browser automation."""
        self.engine, self.operation, self.base_operation = engine, operation, operation
        self.worker_active = True
        self.worker = threading.Thread(target=self.work_loop, args=(work,), daemon=True)
        self.worker.start()

    def drain_human(self):
        while True:
            with self.lock:
                if self.engine.control.stop.is_set():
                    if self.pending_human:
                        self.pending_human.clear()
                        self.event('', 'stopped', '已取消排队的人机验证任务；账号仍为待人机验证。')
                    return
                if not self.pending_human:
                    self.operation = self.base_operation
                    return
                key = self.pending_human.pop(0)
                account = self.credentials.get(key)
                row = self.ledger.get(key)
                self.operation = 'human'
            if account and row and row['status'] == 'human' and not row['submitted_at']:
                try:
                    self.engine.control.skip.clear()
                    self.engine.resume_human(account, TVB_PASSWORD)
                except Exception:
                    self.event(account.email, 'error', '人机验证任务中断；进度已保留。')

    def work_loop(self, work):
        try:
            work()
            while True:
                self.drain_human()
                with self.lock:
                    if not self.pending_human or self.engine.control.stop.is_set():
                        self.worker_active = False
                        self.operation = None
                        return
        except Exception:
            with self.lock:
                self.pending_human.clear()
            self.event('', 'error', '队列意外中断；排队的人机验证未执行，请重新点击账号入口。')
        finally:
            with self.lock:
                self.worker_active = False
                self.operation = None

    def event(self, email, status, message):
        with self.lock:
            self.events.append({'time': now(), 'email': email, 'status': status, 'message': message})
            self.events = self.events[-100:]

    def snapshot(self):
        with self.lock:
            rows = self.ledger.rows()
            for row in rows:
                row['credential_loaded'] = row['email'].lower() in self.credentials
                row['manual_queued'] = row['email'].lower() in self.pending_human
                row['label'] = LABELS[row['status']]
                row['mail_label'] = MAIL_LABELS[row['mail_status']]
                row['registration_label'] = REG_LABELS[row['registration_status']]
                row['activation_label'] = ACT_LABELS[row['activation_status']]
                row['login_label'] = LOGIN_LABELS[row['login_status']]
                row['followup_label'] = FOLLOWUP_LABELS[row['followup_status']]
            return {'demo': self.demo, 'running': self.running(), 'importing': self.importing,
                    'mail_opening': self.mail_opening,
                    'operation': self.operation,
                    'paused': bool(self.engine and self.engine.control.pause.is_set()),
                    'current': self.engine.current if self.engine else None,
                    'current_activity': self.engine.activity if self.engine else '',
                    'rows': rows, 'events': list(self.events)}

    def import_text(self, text):
        with self.lock:
            if self.running() or self.importing or self.mail_opening:
                raise ValueError('请先停止当前队列，再导入邮箱。')
            accounts, duplicates = parse_accounts(text)
            added = self.ledger.import_accounts(accounts)
            for a in accounts:
                self.credentials[a.email.lower()] = a
            self.event('', 'imported', f'已保存 {len(accounts)} 个邮箱；新增 {added} 个任务；忽略 {duplicates} 行重复项。')
            return {'loaded': len(accounts), 'added': added, 'duplicates': duplicates}

    def import_link(self, url):
        if not valid_delivery_link(url):
            raise ValueError('请输入 91kami 的完整提货链接。')
        with self.lock:
            if self.running() or self.importing or self.mail_opening:
                raise ValueError('请等待当前任务结束后再导入。')
            self.importing = True
        try:
            text = fetch_delivery_text(url, self.cdp_endpoint, self.dashboard_url)
            accounts, duplicates = parse_accounts(text)
            with self.lock:
                added = self.ledger.import_accounts(accounts)
                for account in accounts:
                    self.credentials[account.email.lower()] = account
                self.event('', 'imported', f'从链接保存 {len(accounts)} 个邮箱；新增 {added} 个任务；忽略 {duplicates} 行重复项。')
                return {'loaded': len(accounts), 'added': added, 'duplicates': duplicates}
        finally:
            with self.lock:
                self.importing = False

    def start(self, payload):
        with self.lock:
            if self.running() or self.importing or self.mail_opening:
                raise ValueError('已有任务运行中。')
            password = TVB_PASSWORD
            if payload.get('authorized') is not True:
                raise ValueError('请确认邮箱授权、成年及本批次服务条款。')
            mode = payload.get('mode', 'new')
            if mode not in ('new', 'activation'):
                raise ValueError('无效的任务模式。')
            timeout, interval = payload.get('timeout', 180), payload.get('interval', 20)
            if type(timeout) is not int or not 30 <= timeout <= 900:
                raise ValueError('收信等待时间应为 30–900 秒。')
            if type(interval) is not int or not 10 <= interval <= 300:
                raise ValueError('账号间隔应为 10–300 秒。')
            selected = payload.get('emails', [])
            if not isinstance(selected, list) or not all(isinstance(x, str) for x in selected):
                raise ValueError('邮箱选择格式不正确。')
            selected = {s.lower() for s in selected}
            accounts = []
            missing_credentials = False
            for row in self.ledger.rows():
                key = row['email'].lower()
                if selected and key not in selected:
                    continue
                if mode == 'new':
                    eligible = not row['submitted_at'] and row['status'] in ('queued', 'failed', 'stopped')
                else:
                    eligible = bool(row['submitted_at']) and row['status'] in ('awaiting_email', 'review')
                if eligible:
                    if key in self.credentials:
                        accounts.append(self.credentials[key])
                    else:
                        missing_credentials = True
            if not accounts:
                if missing_credentials:
                    raise ValueError('账号只有进度记录，尚未加载邮箱凭据。请导入完整的“邮箱----邮箱密码----Client ID----刷新令牌”后再开始。')
                raise ValueError('当前账号状态不适合此操作；已提交的账号不会再次注册，可尝试“继续待激活账号”。')
            runtime_factory = DemoRuntime if self.demo else lambda: BrowserRuntime(
                self.dashboard_url, self.cdp_endpoint, require_attached=bool(self.cdp_endpoint))
            engine = Engine(self.ledger, self.event, runtime_factory)
            operation = 'activation' if mode == 'activation' else 'register'
            self.launch_worker(engine, operation, lambda: engine.run(
                accounts, password, mode=mode, timeout=timeout,
                interval=.3 if self.demo else interval, between_accounts=self.drain_human))
            self.event('', 'started', f'已开始 {len(accounts)} 个任务。' + ('当前为模拟演示。' if self.demo else ''))
            return {'count': len(accounts)}

    def check(self, payload):
        with self.lock:
            if self.running() or self.importing or self.mail_opening:
                raise ValueError('已有任务运行中。')
            stage = payload.get('stage')
            if stage not in ('mail', 'registration', 'activation', 'login'):
                raise ValueError('未知检查阶段。')
            emails = payload.get('emails')
            if not isinstance(emails, list) or not emails or not all(isinstance(x, str) for x in emails):
                raise ValueError('请先选择要检查的邮箱。')
            selected = {email.lower() for email in emails}
            accounts = [self.credentials[row['email'].lower()] for row in self.ledger.rows()
                        if row['email'].lower() in selected and row['email'].lower() in self.credentials]
            if selected - {account.email.lower() for account in accounts}:
                raise ValueError('部分选中账号尚未保存邮箱凭据，请先导入四字段资料。')
            if not accounts:
                raise ValueError('选中账号尚未保存邮箱凭据，请先导入四字段资料。')
            runtime_factory = DemoRuntime if self.demo else lambda: BrowserRuntime(
                self.dashboard_url, self.cdp_endpoint, require_attached=bool(self.cdp_endpoint))
            engine = Engine(self.ledger, self.event, runtime_factory)
            self.launch_worker(engine, 'check', lambda: engine.check(
                accounts, stage, TVB_PASSWORD, interval=.1 if self.demo else 1,
                between_accounts=self.drain_human))
            stage_name = {'mail':'邮箱状态', 'registration':'注册', 'activation':'激活', 'login':'登录'}[stage]
            self.event('', 'started', f'开始检查 {len(accounts)} 个账号的{stage_name}阶段。')
            return {'count': len(accounts)}

    def resume_human(self, email):
        with self.lock:
            if self.importing or self.mail_opening:
                raise ValueError('请等待当前邮箱操作结束。')
            if not isinstance(email, str):
                raise ValueError('请选择待人机验证的账号。')
            key = email.lower()
            account = self.credentials.get(key)
            row = self.ledger.get(key)
            if not account or not row or row['status'] != 'human' or row['submitted_at']:
                raise ValueError('该账号当前不处于待人机验证状态，或已有提交记录。')
            if not self.demo and not self.cdp_endpoint:
                raise ValueError('请通过 start.command 重新打开同窗口控制面板。')
            if key in self.pending_human or (self.running() and self.operation == 'human'
                                             and self.engine.current == account.email):
                return {'queued': True}
            queued = self.running()
            self.pending_human.append(key)
            self.event(account.email, 'human_queued', '已加入串行人机验证队列；轮到此账号时打开注册页。')
            if not queued:
                runtime_factory = DemoRuntime if self.demo else lambda: BrowserRuntime(
                    self.dashboard_url, self.cdp_endpoint, require_attached=True)
                engine = Engine(self.ledger, self.event, runtime_factory)
                self.launch_worker(engine, 'human', lambda: None)
            return {'queued': queued}

    def open_mail(self, email):
        with self.lock:
            if self.demo:
                raise ValueError('演示模式不连接邮箱工具。')
            if self.running() or self.importing or self.mail_opening:
                raise ValueError('请等待当前操作结束后再查看邮件。')
            if not isinstance(email, str) or email.lower() not in self.credentials:
                raise ValueError('该邮箱尚未保存四字段凭据。')
            if not self.cdp_endpoint:
                raise ValueError('请通过 start.command 重新打开同窗口控制面板。')
            account = self.credentials[email.lower()]
            self.mail_opening = True
        try:
            with BrowserRuntime(self.dashboard_url, self.cdp_endpoint, require_attached=True) as runtime:
                old_viewers = [page for page in runtime.context.pages
                               if page.url.startswith(MAIL_URL)
                               and page.evaluate('window.name') == 'tvb-mail-viewer']
                task = runtime.task(account, Control())
                task.tvb.close()
                task.open_mailbox()
                for page in old_viewers:
                    if not page.is_closed():
                        page.close()
            self.event(account.email, 'mail_opened', '已在邮箱工具打开此账号的收件箱。')
            return {}
        except TaskIssue as exc:
            self.event(account.email, 'mail_error', str(exc))
            raise ValueError(str(exc)) from None
        except Exception:
            message = '无法连接当前任务浏览器，请通过 start.command 重新打开控制面板。'
            self.event(account.email, 'mail_error', message)
            raise ValueError(message) from None
        finally:
            with self.lock:
                self.mail_opening = False

    def action(self, action, payload):
        with self.lock:
            if action == 'clear_credentials':
                if self.running() or self.importing or self.mail_opening:
                    raise ValueError('请先停止当前队列。')
                self.ledger.clear_accounts()
                self.credentials.clear()
                return {}
            if action == 'set_followup':
                emails = payload.get('emails', [])
                if not isinstance(emails, list):
                    raise ValueError('账号选择格式不正确。')
                count = self.ledger.set_followup(emails, payload.get('status'), payload.get('note', ''))
                self.event('', 'followup', f'已更新 {count} 个账号的后续人工任务。')
                return {'count': count}
            if not self.running() or not self.engine:
                raise ValueError('没有正在运行的任务。')
            control = self.engine.control
            if action == 'pause':
                control.pause.set()
            elif action == 'resume':
                control.pause.clear()
            elif action == 'stop':
                control.stop.set()
                control.pause.clear()
            elif action == 'skip':
                if not self.engine.current:
                    raise ValueError('当前没有可跳过的账号。')
                control.skip.set()
                control.pause.clear()
            elif action == 'focus':
                control.focus.set()
            elif action == 'demo_continue' and self.demo:
                control.demo_continue.set()
            elif action == 'confirm_success':
                email = self.engine.current
                if not email or self.ledger.get(email)['status'] != 'review' or payload.get('confirmed') is not True:
                    raise ValueError('仅能确认当前等待核对的账号。')
                self.ledger.progress(email, activation='activated')
                self.ledger.set_followup([email], 'todo', '')
                self.ledger.set(email, 'success', '用户确认账号已激活。', verified_by='user')
                self.event(email, 'success', '用户手动确认成功。')
                control.skip.set()
                control.pause.clear()
            else:
                raise ValueError('不支持的操作。')
            return {}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, service):
        self.service, self.token = service, secrets.token_urlsafe(32)
        super().__init__(address, Handler)
        self.origin = f'http://127.0.0.1:{self.server_port}'


class Handler(BaseHTTPRequestHandler):
    server_version = 'LocalQueue/2'

    def log_message(self, *args):
        pass  # Request paths/headers may contain tokens. Never log them.

    def reply(self, status, data, kind='application/json; charset=utf-8', attachment=False):
        if isinstance(data, (dict, list)):
            data = json.dumps(data, ensure_ascii=False).encode('utf-8')
        elif isinstance(data, str):
            data = data.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
        if attachment:
            self.send_header('Content-Disposition', 'attachment; filename="tvb-results.csv"')
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def allowed(self, auth=False):
        if self.client_address[0] != '127.0.0.1' or self.headers.get('Host') != self.server.origin.split('//')[1]:
            self.reply(403, {'error': '仅允许本机访问。'})
            return False
        origin = self.headers.get('Origin')
        if origin and origin != self.server.origin:
            self.reply(403, {'error': '来源不匹配。'})
            return False
        if auth and not hmac.compare_digest(self.headers.get('X-App-Token', ''), self.server.token):
            self.reply(403, {'error': '会话失效，请重新打开启动窗口提供的本地页面。'})
            return False
        return True

    def do_GET(self):
        path = urlsplit(self.path).path
        if not self.allowed(auth=path.startswith('/api/')):
            return
        if path == '/api/state':
            self.reply(200, self.server.service.snapshot())
        elif path == '/api/export':
            self.reply(200, self.server.service.ledger.export_csv(), 'text/csv; charset=utf-8', True)
        elif path in ('/', '/app.js', '/style.css', '/lifecycle.css'):
            filename, mime = {'/': ('index.html', 'text/html; charset=utf-8'),
                              '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                              '/style.css': ('style.css', 'text/css; charset=utf-8'),
                              '/lifecycle.css': ('lifecycle.css', 'text/css; charset=utf-8')}[path]
            self.reply(200, (ROOT / 'web' / filename).read_bytes(), mime)
        else:
            self.reply(404, {'error': '页面不存在。'})

    def do_POST(self):
        if not self.allowed(auth=True):
            return
        try:
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                raise ValueError('请求格式不正确。')
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                raise ValueError('请求长度不正确。') from None
            if not 0 < length <= 12_100_000:
                raise ValueError('请求过大或为空。')
            self.connection.settimeout(15)
            payload = json.loads(self.rfile.read(length).decode('utf-8'))
            if not isinstance(payload, dict):
                raise ValueError('请求格式不正确。')
            path = urlsplit(self.path).path
            service = self.server.service
            if path == '/api/import':
                result = service.import_text(payload.get('text'))
            elif path == '/api/import-link':
                result = service.import_link(payload.get('url'))
            elif path == '/api/open-mail':
                result = service.open_mail(payload.get('email'))
            elif path == '/api/resume-human':
                result = service.resume_human(payload.get('email'))
            elif path == '/api/start':
                result = service.start(payload)
            elif path == '/api/check':
                result = service.check(payload)
            elif path == '/api/action':
                result = service.action(payload.get('action'), payload)
            elif path == '/api/shutdown':
                if service.importing or service.mail_opening:
                    raise ValueError('正在读取邮箱，请等待完成后退出。')
                if service.running():
                    service.action('stop', {})
                self.reply(200, {'ok': True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            else:
                self.reply(404, {'error': '接口不存在。'})
                return
            self.reply(200, {'ok': True, **result})
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.reply(400, {'error': '请使用正确的 UTF-8 JSON 请求。'})
        except ValueError as exc:
            self.reply(400, {'error': str(exc)})
        except Exception:
            self.reply(500, {'error': '本地操作失败；未返回可能包含凭据的异常详情。'})


def launch_control_browser(url):
    """Open the dashboard in a temporary Chromium profile for later CDP tab control."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
    profile = tempfile.TemporaryDirectory(prefix='tvb-browser-')
    command = [executable, f'--user-data-dir={profile.name}', '--remote-debugging-address=127.0.0.1',
               '--remote-debugging-port=0', '--no-first-run', '--no-default-browser-check', url]
    process = None
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = Path(profile.name) / 'DevToolsActivePort'
        for _ in range(150):
            if port_file.exists():
                port = port_file.read_text().splitlines()[0]
                if port.isdigit():
                    return process, profile, f'http://127.0.0.1:{port}'
            if process.poll() is not None:
                break
            time.sleep(.1)
    except Exception:
        pass
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    profile.cleanup()
    return None, None, None


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument('--demo', action='store_true', help='不连接第三方的界面演示')
    p.add_argument('--no-open', action='store_true')
    p.add_argument('--port', type=int, default=0)
    p.add_argument('--data-dir', type=Path, default=None)
    args = p.parse_args()
    data = args.data_dir or ROOT / ('demo-data' if args.demo else 'data')
    data.mkdir(parents=True, exist_ok=True)
    # macOS/Linux single instance guard, without leaving stale PID locks.
    import fcntl
    lock = (data / 'instance.lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('该数据目录已有程序运行，请使用原窗口。')
        return 1
    ledger = Ledger(data / 'tasks.sqlite3')
    if not args.demo:
        ledger.seed_previous(ROOT / 'previous-results.csv')
    service = Service(ledger, args.demo)
    if args.demo:
        service.import_text('demo@example.com----DEMO_ONLY----00000000-0000-0000-0000-000000000001----DEMO_ONLY')
    server = Server(('127.0.0.1', args.port), service)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    link = server.origin + '/#' + server.token
    service.dashboard_url = link
    browser_process = browser_profile = None
    print('TVB 批量注册工具已启动。' + ('【模拟演示，不会注册真实账号】' if args.demo else ''))
    print('本机控制面板：' + link)
    print('请保留此窗口；可在界面点“退出工具”正常关闭。')
    if not args.no_open:
        if not args.demo:
            try:
                browser_process, browser_profile, service.cdp_endpoint = launch_control_browser(link)
            except Exception:
                browser_process = browser_profile = service.cdp_endpoint = None
        if browser_process is None:
            if not args.demo:
                print('同窗口浏览器未能启动，已改用默认浏览器打开控制面板。')
            webbrowser.open(link)
    try:
        server_thread.join()
    except KeyboardInterrupt:
        server.shutdown()
        server_thread.join(timeout=5)
    finally:
        if service.running():
            service.engine.control.stop.set()
            service.engine.control.pause.clear()
            service.worker.join(timeout=60)
        server.server_close()
        if not service.running():
            ledger.close()
        if browser_process is not None:
            if browser_process.poll() is None:
                browser_process.terminate()
                try:
                    browser_process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    browser_process.kill()
                    browser_process.wait(timeout=5)
            browser_profile.cleanup()
        lock.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
