"""Isolated, operator-owned browser sessions for manual reCAPTCHA work."""
import os
import queue
import threading
import time

from automation import BrowserTask, Cancelled, Control, TaskIssue


class HumanSession:
    WIDTH = 1180
    HEIGHT = 790

    def __init__(self, ledger, account, claim, password, demo, notify, submitted, finished):
        self.ledger, self.account, self.claim = ledger, account, claim
        self.password, self.demo = password, demo
        self.notify, self.submitted, self.finished = notify, submitted, finished
        self.commands = queue.Queue(maxsize=100)
        self.stop = threading.Event()
        self.complete = threading.Event()
        self.lock = threading.RLock()
        self.frame = None
        self.state = 'starting'
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()

    def snapshot(self):
        with self.lock:
            return {'state': self.state, 'has_frame': self.frame is not None,
                    'width': self.WIDTH, 'height': self.HEIGHT}

    def image(self):
        with self.lock:
            return self.frame

    def input(self, command):
        if self.state != 'ready':
            raise ValueError('认证页面当前不可操作。')
        if not isinstance(command, dict):
            raise ValueError('页面操作格式不正确。')
        kind = command.get('type')
        if kind not in ('click', 'move', 'down', 'up', 'wheel', 'key', 'text'):
            raise ValueError('不支持的页面操作。')
        if kind in ('click', 'move', 'down', 'up', 'wheel'):
            x, y = command.get('x'), command.get('y')
            if not isinstance(x, (int, float)) or not isinstance(y, (int, float)) or not 0 <= x <= self.WIDTH or not 0 <= y <= self.HEIGHT:
                raise ValueError('页面坐标超出范围。')
        if kind in ('key', 'text'):
            value = command.get('value')
            if not isinstance(value, str) or len(value) > 200:
                raise ValueError('输入内容过长。')
            if kind == 'key' and value not in ('Backspace','Delete','Tab','Enter','Escape','ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Space'):
                raise ValueError('不支持的按键。')
        try:
            self.commands.put_nowait(command)
        except queue.Full:
            raise ValueError('页面操作过快，请稍后重试。') from None

    def demo_complete(self):
        if not self.demo:
            raise ValueError('仅演示模式可直接完成。')
        self.complete.set()

    def _set_state(self, value):
        with self.lock:
            self.state = value

    def _apply(self, page, command):
        kind = command['type']
        if kind == 'click':
            page.mouse.click(command['x'], command['y'])
        elif kind == 'move':
            page.mouse.move(command['x'], command['y'])
        elif kind == 'down':
            page.mouse.move(command['x'], command['y'])
            page.mouse.down()
        elif kind == 'up':
            page.mouse.move(command['x'], command['y'])
            page.mouse.up()
        elif kind == 'wheel':
            page.mouse.move(command['x'], command['y'])
            page.mouse.wheel(float(command.get('dx', 0)), float(command.get('dy', 0)))
        elif kind == 'key':
            page.keyboard.press(command['value'])
        else:
            page.keyboard.type(command['value'])

    def _submit(self, task=None):
        claim_id, owner = self.claim['claim_id'], self.claim['owner']
        self.ledger.claim_human_submission(owner, claim_id)
        self.ledger.progress(self.account.email, registration='submitted')
        self._set_state('submitting')
        self.notify(self.account.email, 'submitting', '人工验证已完成，正在提交一次注册请求。')
        if task is not None:
            task.submit()
        self.ledger.complete_human_registration(owner, claim_id)
        self._set_state('done')
        self.notify(self.account.email, 'activation_queued', '注册页面已关闭，激活检查已加入后台队列。')
        self.submitted(self.account.email)

    def _run_demo(self):
        self._set_state('ready')
        while not self.stop.is_set() and time.time() < self.claim['deadline']:
            if self.complete.wait(.2):
                self._submit()
                return

    def _run_browser(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            headless = os.environ.get('TVB_HUMAN_HEADLESS', '1') == '1'
            options = {'headless':headless}
            if headless:
                options['channel'] = 'chromium'
            browser = pw.chromium.launch(**options)
            try:
                context = browser.new_context(viewport={'width':self.WIDTH,'height':self.HEIGHT},
                                              locale='zh-TW', timezone_id='Asia/Shanghai')
                dashboard = context.new_page()
                control = Control()
                control.stop = self.stop
                task = BrowserTask(context, dashboard, self.account, control)
                task.fill_registration(self.password, paced=True)
                page = task.tvb
                self._set_state('ready')
                last_frame = 0
                while not self.stop.is_set() and time.time() < self.claim['deadline']:
                    try:
                        command = self.commands.get(timeout=.1)
                        self._apply(page, command)
                    except queue.Empty:
                        pass
                    if time.monotonic() - last_frame >= .35:
                        try:
                            frame = page.screenshot(type='jpeg', quality=65, timeout=5000)
                            with self.lock:
                                self.frame = frame
                        except Exception:
                            pass
                        last_frame = time.monotonic()
                    if task.captcha_ready():
                        self._submit(task)
                        return
            finally:
                browser.close()

    def _run(self):
        try:
            if self.demo:
                self._run_demo()
            else:
                self._run_browser()
            if self.state != 'done':
                self.ledger.release_human_claim(self.claim['owner'], self.claim['claim_id'],
                                                '本次认证已结束；账号已返回待认证队列。')
                self._set_state('expired')
        except Cancelled:
            self.ledger.release_human_claim(self.claim['owner'], self.claim['claim_id'],
                                            '本次认证已结束；账号已返回待认证队列。')
            self._set_state('expired')
        except Exception:
            row = self.ledger.get(self.account.email)
            if row and row['submitted_at']:
                self.ledger.set(self.account.email, 'review',
                                '人工认证提交结果不明；为防止重复注册，未自动重试。')
                self.ledger.finish_human_claim(self.claim['owner'], self.claim['claim_id'])
            else:
                self.ledger.release_human_claim(self.claim['owner'], self.claim['claim_id'],
                                                '认证页面异常，已返回待认证队列。')
            self._set_state('error')
            self.notify(self.account.email, 'error', '人工认证会话中断；详细异常已隐藏。')
        finally:
            self.finished(self.claim['claim_id'])


class HumanSessionManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.sessions = {}

    def get(self, claim_id):
        with self.lock:
            return self.sessions.get(claim_id)

    def active_count(self):
        with self.lock:
            return len(self.sessions)

    def start(self, session):
        with self.lock:
            existing = self.sessions.get(session.claim['claim_id'])
            if existing:
                return existing
            self.sessions[session.claim['claim_id']] = session
        try:
            session.start()
        except Exception:
            self.remove(session.claim['claim_id'])
            raise
        return session

    def stop(self, claim_id):
        session = self.get(claim_id)
        if session:
            session.close()

    def remove(self, claim_id):
        with self.lock:
            self.sessions.pop(claim_id, None)

    def close(self):
        with self.lock:
            sessions = list(self.sessions.values())
        for session in sessions:
            session.close()
        deadline = time.monotonic() + 45
        for session in sessions:
            session.thread.join(timeout=max(0, deadline-time.monotonic()))
        return not any(session.thread.is_alive() for session in sessions)
