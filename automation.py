"""Visible-browser workflow. Captchas are left to the user; no bypass or stealth."""
import re
from contextlib import ExitStack
import random
import threading
import time
from datetime import datetime
from urllib.parse import urlsplit

from core import LABELS, TZ, links_in, new_link, now

MAIL_URL = 'https://app.wyx66.com/'
REGISTER_URL = 'https://id.tvb.com/tc/registration?appType=tvbcom'
LOGIN_URL = 'https://id.tvb.com/tc/login?appType=tvbcom'
REGISTRATION_ACTION_DELAY = (2, 4)


class TaskIssue(Exception):
    def __init__(self, message, halt_batch=False):
        super().__init__(message)
        self.halt_batch = halt_batch


class Cancelled(Exception):
    pass


class Skipped(Exception):
    pass


class Control:
    def __init__(self):
        self.stop = threading.Event()
        self.pause = threading.Event()
        self.skip = threading.Event()
        self.focus = threading.Event()
        self.demo_continue = threading.Event()

    def checkpoint(self, page=None):
        while True:
            if self.stop.is_set():
                raise Cancelled()
            if self.skip.is_set():
                raise Skipped()
            if self.focus.is_set() and page:
                page.bring_to_front()
                self.focus.clear()
            if not self.pause.is_set():
                return
            if page:
                page.wait_for_timeout(200)
            else:
                self.stop.wait(.2)

    def sleep(self, seconds, page=None):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.checkpoint(page)
            if page:
                page.wait_for_timeout(min(200, max(1, (until - time.monotonic()) * 1000)))
            else:
                self.stop.wait(min(.2, max(0, until - time.monotonic())))


def guard(page):
    text = page.locator('body').inner_text(timeout=10000)
    pattern = r'automated (?:traffic|requests)|unusual traffic|access denied|too many requests|访问被拒绝|訪問被拒絕'
    check_text = text
    if re.search(pattern, text, re.I) and urlsplit(page.url).hostname == 'app.wyx66.com':
        # Mail previews are user data; a message can mention access denied without
        # the mailbox tool itself denying access.
        check_text = page.locator('body').evaluate('''body => {
          const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
          const visible = [];
          while (walker.nextNode()) {
            const parent = walker.currentNode.parentElement;
            if (parent && !parent.closest('.email-list-item'))
              visible.push(walker.currentNode.textContent);
          }
          return visible.join(' ');
        }''')
    if re.search(pattern, check_text, re.I):
        raise TaskIssue('网站拒绝访问或限制请求，整批已停止。', halt_batch=True)
    return text


class BrowserRuntime:
    verification_source = 'browser'
    def __init__(self, dashboard_url=None, cdp_endpoint=None, require_attached=False, headless=False):
        self.dashboard_url = dashboard_url
        self.cdp_endpoint = cdp_endpoint
        self.require_attached = require_attached
        self.headless = headless

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self.pw = sync_playwright().start()
        try:
            self.attached = False
            if self.cdp_endpoint:
                try:
                    self.browser = self.pw.chromium.connect_over_cdp(self.cdp_endpoint, timeout=5000)
                    self.context = self.browser.contexts[0]
                    self.attached = True
                except Exception:
                    if self.require_attached:
                        raise RuntimeError('无法连接当前任务浏览器。') from None
                    self.attached = False
            if not self.attached:
                if self.require_attached:
                    raise RuntimeError('当前任务浏览器不可用。')
                options = {'headless': self.headless}
                if self.headless:
                    # start.command installs full Chromium without the separate headless shell.
                    options['channel'] = 'chromium'
                self.browser = self.pw.chromium.launch(**options)
                self.context = self.browser.new_context(locale='zh-TW', timezone_id='Asia/Shanghai')
            self.context.set_default_timeout(12000)
            base_url = self.dashboard_url.split('#', 1)[0] if self.dashboard_url else None
            self.dashboard = next((page for page in self.context.pages
                                   if base_url and page.url.startswith(base_url)), None)
            if self.dashboard is None:
                self.dashboard = self.context.new_page()
            if self.dashboard_url and self.dashboard.url == 'about:blank':
                self.dashboard.goto(self.dashboard_url, wait_until='domcontentloaded')
        except Exception:
            if hasattr(self, 'browser') and not self.attached and not self.require_attached:
                self.browser.close()
            self.pw.stop()
            raise
        return self

    def __exit__(self, *args):
        if self.attached:
            self.pw.stop()
            return
        try:
            self.context.close()
        finally:
            try:
                self.browser.close()
            finally:
                self.pw.stop()

    def task(self, account, control):
        return BrowserTask(self.context, self.dashboard, account, control)


class BrowserTask:
    def __init__(self, context, dashboard, account, control):
        self.account, self.control = account, control
        self.context, self.dashboard = context, dashboard
        self.mail, self.tvb = self.context.new_page(), self.context.new_page()

    def close(self):
        # Keep the dashboard tab open, but remove third-party state before the next account.
        session = self.context.new_cdp_session(self.dashboard)
        try:
            for origin in ('https://app.wyx66.com', 'https://id.tvb.com', 'https://www.tvb.com'):
                session.send('Storage.clearDataForOrigin', {'origin': origin, 'storageTypes': 'all'})
        finally:
            session.detach()
        for page in (self.mail, self.tvb):
            if not page.is_closed():
                page.close()
        self.context.clear_cookies()
        self.dashboard.bring_to_front()

    def ready(self):
        deadline = time.monotonic() + 60
        refresh = self.mail.get_by_role('button', name='刷新邮件', exact=True)
        while time.monotonic() < deadline:
            self.control.checkpoint(self.mail)
            body = guard(self.mail)
            row = self.mail.get_by_role('row').filter(has=self.mail.get_by_text(self.account.email, exact=True))
            if row.count() and re.search(r'封禁|失效|无效|過期|过期', row.inner_text()):
                raise TaskIssue('邮箱工具将凭据标记封禁、失效或过期。')
            if re.search(r'获取邮件失败|获取失败|Failed to fetch|invalid_grant', body, re.I):
                raise TaskIssue('邮箱读取失败，请更新有效的邮箱凭据。')
            if refresh.count() and refresh.is_visible() and refresh.is_enabled() and '正在加载邮件' not in body:
                return
            self.control.sleep(.5, self.mail)
        raise TaskIssue('收信检查超时，未自动重复导入或提交。')

    def messages(self):
        return self.mail.locator('.email-list-item').evaluate_all('''els => els.map(e => ({
          subject:e.querySelector('.email-list-item-subject')?.textContent?.trim() || '',
          preview:e.querySelector('.email-list-item-preview')?.textContent || '',
          date:e.querySelector('.email-list-item-date')?.textContent || ''
        }))''')

    def refresh_folder(self, name):
        self.control.checkpoint(self.mail)
        self.mail.get_by_role('tab', name=name, exact=True).click()
        self.control.sleep(.4, self.mail)
        self.ready()
        self.mail.get_by_role('button', name='刷新邮件', exact=True).click()
        self.control.sleep(.4, self.mail)
        self.ready()
        return self.messages()

    def prepare_mail(self):
        self.control.checkpoint()
        self.mail.bring_to_front()
        self.mail.goto(MAIL_URL, wait_until='domcontentloaded')
        guard(self.mail)
        self.mail.get_by_role('button', name='导入邮箱', exact=True).click()
        self.mail.get_by_role('textbox').last.fill(self.account.import_line())
        self.mail.get_by_role('button', name='追加导入', exact=True).click()
        row = self.mail.get_by_role('row').filter(has=self.mail.get_by_text(self.account.email, exact=True))
        row.get_by_role('button', name='查看', exact=True).wait_for(timeout=45000)
        if '封禁' in row.inner_text():
            raise TaskIssue('邮箱工具标记封禁，未提交 TVB 注册。')
        row.get_by_role('button', name='查看', exact=True).click()
        self.control.sleep(.5, self.mail)
        self.ready()
        messages = []
        for folder in ('收件箱', '垃圾箱'):
            messages += self.refresh_folder(folder)
        old = set().union(*(links_in(m['preview']) for m in messages)) if messages else set()
        return old, any(m['subject'] == 'TVB 會員賬戶確認電郵' for m in messages)

    def open_mailbox(self):
        """Leave this account's inbox visible for manual reading."""
        stage = '打开邮箱工具'
        try:
            self.control.checkpoint(self.mail)
            self.mail.goto(MAIL_URL, wait_until='domcontentloaded')
            self.mail.evaluate("window.name = 'tvb-mail-viewer'")
            guard(self.mail)
            self.mail.get_by_role('button', name='导入邮箱', exact=True).wait_for(timeout=20000)
            row = self.mail.get_by_role('row').filter(has=self.mail.get_by_text(self.account.email, exact=True))
            self.control.sleep(.5, self.mail)
            if not row.count():
                stage = '导入邮箱'
                self.mail.get_by_role('button', name='导入邮箱', exact=True).click()
                self.mail.get_by_role('textbox').last.fill(self.account.import_line())
                self.mail.get_by_role('button', name='追加导入', exact=True).click()
            stage = '等待邮箱导入结果'
            row.wait_for(timeout=45000)
            if re.search(r'封禁|失效|无效|過期|过期', row.inner_text()):
                raise TaskIssue('邮箱工具标记凭据不可用，无法查看邮件。页面已保留供核对。')
            stage = '进入收件箱'
            view = row.get_by_role('button', name='查看', exact=True)
            view.wait_for(timeout=15000)
            view.click()
            self.ready()
            self.mail.get_by_role('tab', name='收件箱', exact=True).click()
            self.ready()
        except TaskIssue as exc:
            if '页面已保留供核对' in str(exc):
                raise
            raise TaskIssue(f'{exc} 页面已保留供核对。', exc.halt_batch) from None
        except Exception:
            raise TaskIssue(f'邮箱工具在“{stage}”步骤未完成，页面已保留供核对。') from None
        finally:
            if not self.mail.is_closed():
                self.mail.bring_to_front()

    def fill_registration(self, password, paced=False):
        self.control.checkpoint()
        # Spread page navigation and form writes across concurrent verification sessions.
        def pause():
            if paced:
                self.control.sleep(random.uniform(*REGISTRATION_ACTION_DELAY), self.tvb)

        pause()
        self.tvb.goto(REGISTER_URL, wait_until='domcontentloaded')
        guard(self.tvb)
        pause()
        self.tvb.locator('#loginEmail').fill(self.account.email)
        pause()
        self.tvb.locator('#loginNewpw').fill(password)
        pause()
        self.tvb.locator('#loginConfirmpw').fill(password)
        # The local user explicitly acknowledges these terms for the batch in the GUI.
        pause()
        self.tvb.locator('#readTC').check()
        pause()
        self.tvb.locator('#acceptPromo').check()
        self.tvb.bring_to_front()

    def captcha_ready(self):
        self.control.checkpoint(self.tvb)
        guard(self.tvb)
        # Read completion only. Never generate, export or inject challenge tokens.
        return self.tvb.locator('[name="g-recaptcha-response"]').evaluate_all(
            'els => els.some(e => !!e.value && e.value.trim().length > 0)')

    def submit(self):
        self.control.checkpoint(self.tvb)
        self.tvb.get_by_role('button', name='提交並發送驗證電郵', exact=True).click()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            self.control.checkpoint(self.tvb)
            body = guard(self.tvb)
            if (self.tvb.get_by_role('heading', name='驗證電郵已發送到', exact=True).count()
                    and self.account.email.lower() in body.lower()):
                return
            if re.search(r'已被註冊|已經註冊|已被注册|already registered', body, re.I):
                raise TaskIssue('网站提示邮箱已注册，需要人工核对，未重试。')
            if re.search(r'驗證失敗|验证失败|驗證碼不正確|captcha.*(?:invalid|failed)', body, re.I):
                raise TaskIssue('人机验证未被接受，未重复提交。')
            self.control.sleep(.4, self.tvb)
        raise TaskIssue('提交结果未能确认，需要在 TVB 核对，未自动重试。')

    def wait_link(self, old, submitted_at, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            messages = []
            for folder in ('收件箱', '垃圾箱'):
                messages += self.refresh_folder(folder)
            try:
                link = new_link(messages, old)
            except ValueError as exc:
                raise TaskIssue(str(exc)) from None
            if link:
                return link
            self.control.sleep(15, self.mail)
        raise TaskIssue('等待新激活邮件超时；保留待激活记录，可稍后继续激活。')

    def activate(self, link, on_open=None):
        self.control.checkpoint(self.tvb)
        self.tvb.goto(link, wait_until='domcontentloaded')
        self.tvb.bring_to_front()
        if on_open:
            on_open()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.control.checkpoint(self.tvb)
            body = guard(self.tvb)
            if re.search(r'連結已失效|連結無效|链接已失效|驗證失敗|link.*expired', body, re.I):
                raise TaskIssue('激活链接未被接受，需要人工核对。')
            if re.search(r'驗證成功|验证成功|電郵.*(?:確認成功|驗證完成)|邮箱.*(?:确认成功|验证完成)|'
                         r'賬戶.*(?:已啟用|已激活)|账户.*(?:已启用|已激活)|'
                         r'email (?:verified|verification successful)|account activated', body, re.I):
                return True
            self.control.sleep(.5, self.tvb)
        return False

    def check_login(self, password, on_step=None):
        self.control.checkpoint(self.tvb)
        self.tvb.goto(LOGIN_URL, wait_until='domcontentloaded')
        guard(self.tvb)
        if on_step:
            on_step('登录页已打开，正在填写邮箱和密码。')
        self.tvb.locator('#loginEmail').fill(self.account.email)
        self.tvb.locator('#loginPassword').fill(password)
        auto_login = self.tvb.locator('#autoLogin')
        if auto_login.count() and auto_login.is_checked():
            auto_login.uncheck()
        self.tvb.bring_to_front()
        self.tvb.locator('#login_submit').click()
        if on_step:
            on_step('已提交登录，正在判断 TVB 页面结果。')
        for _ in range(20):
            self.control.checkpoint(self.tvb)
            destination = urlsplit(self.tvb.url)
            if (destination.scheme == 'https' and destination.hostname == 'id.tvb.com'
                    and destination.path.rstrip('/') == '/tc/loginSuccess'):
                if on_step:
                    on_step('已跳转到 TVB 登录成功页，确认登录成功。')
                return True
            body = guard(self.tvb)
            if re.search(r'密碼輸入不正確|密码.*不正确|incorrect password|帳號或密碼.*錯誤', body, re.I):
                raise TaskIssue('TVB 拒绝登录密码；未自动重试。')
            # TVB's tvbcom flow returns to the main site after accepting login.
            # The destination need not display the email or a logout control.
            destination = urlsplit(self.tvb.url)
            if destination.scheme == 'https' and destination.hostname in ('tvb.com', 'www.tvb.com'):
                if on_step:
                    on_step('已跳转到 TVB 页面，确认登录成功。')
                return True
            if destination.hostname in ('id.tvb.com', 'www.tvb.com'):
                logout = self.tvb.get_by_role('link', name=re.compile(r'^(登出|退出登入|Log\s*out|Sign\s*out)$', re.I))
                button = self.tvb.get_by_role('button', name=re.compile(r'^(登出|退出登入|Log\s*out|Sign\s*out)$', re.I))
                if self.account.email.lower() in body.lower() and any(
                        x.is_visible() for x in logout.all() + button.all()):
                    return True
            self.control.sleep(.5, self.tvb)
        return False


class Engine:
    def __init__(self, ledger, notify, runtime_factory=BrowserRuntime):
        self.ledger, self.notify, self.runtime_factory = ledger, notify, runtime_factory
        self.control = Control()
        self.current = None
        self.activity = ''
        self.runtime_error = False
        self.batch_halted = False

    def announce(self, email, status, message):
        self.activity = message
        self.notify(email, status, message)

    def update(self, email, status, note='', verified_by=''):
        self.ledger.set(email, status, note, verified_by=verified_by)
        self.announce(email, status, note)

    def check(self, accounts, stage, password, interval=1, between_accounts=None,
              activation_timeout=30):
        stage_name = {'mail': '邮箱状态', 'registration': '注册',
                      'activation': '激活', 'login': '登录'}
        self.runtime_error = False
        try:
            with self.runtime_factory() as runtime:
                for index, account in enumerate(accounts):
                    self.control.skip.clear()
                    self.control.checkpoint()
                    self.current = account.email
                    task = None
                    try:
                        task = runtime.task(account, self.control)
                        if stage == 'login':
                            self.ledger.progress(account.email, login='checking')
                            self.announce(account.email, 'checking_login', '正在打开 TVB 登录页并检查登录结果。')
                            confirmed = task.check_login(password, on_step=lambda message:
                                                         self.announce(account.email, 'checking_login', message))
                            value, note = ('success', '登录后进入 TVB 成功页、主站，或页面显示匹配邮箱及登出控件。') if confirmed else (
                                'review', '登录页面未能明确确认结果，请人工核对。')
                            self.ledger.progress(account.email, login=value)
                        elif stage == 'activation' and self.ledger.get(account.email)['activation_status'] in ('activated', 'verified'):
                            self.ledger.ensure_activated_status(account.email)
                            row = self.ledger.get(account.email)
                            if row['login_status'] == 'success':
                                note = '此前已确认激活及登录。'
                            else:
                                self.ledger.enqueue_login_followup(account.email)
                                note = '此前已确认激活；登录检查已加入后台队列。'
                        else:
                            stage_action = {
                                'mail': '正在导入邮箱并检查收件箱及垃圾箱。',
                                'registration': '正在检查邮箱内的 TVB 注册记录。',
                                'activation': '正在查找对应的 TVB 激活邮件。',
                            }[stage]
                            self.announce(account.email, f'checking_{stage}', stage_action)
                            _, has_history = task.prepare_mail()
                            self.ledger.progress(account.email, mail='usable')
                            if stage == 'mail':
                                note = '邮箱工具可查看收件箱和垃圾箱。'
                            elif stage == 'registration':
                                row = self.ledger.get(account.email)
                                value = ('confirmed' if row['registration_status'] == 'confirmed' else
                                         'existing' if has_history else
                                         'submitted' if row['submitted_at'] else 'review')
                                self.ledger.progress(account.email, registration=value)
                                if value in ('confirmed', 'existing') and row['activation_status'] not in ('activated', 'verified'):
                                    if row['activation_status'] in ('not_started', 'review', 'failed'):
                                        self.ledger.progress(account.email, activation='awaiting_email')
                                    self.ledger.set(account.email, 'awaiting_email')
                                    self.ledger.enqueue_job(account.email, 'activation')
                                note = ('此前已确认注册提交。' if value == 'confirmed' else
                                        '已有本工具提交记录；尚未确认 TVB 是否接受。' if row['submitted_at'] else
                                        '发现 TVB 注册确认邮件。' if has_history else
                                        '未发现 TVB 确认邮件，无法据此判定未注册。')
                            else:
                                row = self.ledger.get(account.email)
                                if row['activation_status'] in ('activated', 'verified'):
                                    self.ledger.ensure_activated_status(account.email)
                                    note = '此前已确认激活，未重复打开链接。'
                                elif not row['submitted_at'] and row['registration_status'] != 'existing':
                                    self.ledger.progress(account.email, activation='review')
                                    note = '缺少精确提交时间，无法安全匹配激活邮件。'
                                else:
                                    link = task.wait_link(set(), row['submitted_at'], activation_timeout)
                                    self.ledger.progress(account.email, activation='link_found')
                                    self.announce(account.email, 'activation_link_found',
                                                  '已收到激活邮件，正在点击激活链接。')

                                    def opened():
                                        self.ledger.progress(account.email, activation='link_opened')
                                        self.announce(account.email, 'activation_verifying',
                                                      '激活链接已打开，正在验证激活结果。')

                                    if task.activate(link, on_open=opened):
                                        self.ledger.progress(account.email, activation='activated')
                                        self.ledger.ensure_activated_status(account.email)
                                        self.ledger.set_followup([account.email], 'todo', '')
                                        self.ledger.set(account.email, 'success',
                                                        '激活页面显示成功。', verified_by='browser')
                                        self.ledger.enqueue_login_followup(account.email)
                                        note = '激活页面显示成功；登录检查已加入后台队列。'
                                    else:
                                        note = '激活页面未明确显示成功，后台稍后复查；也可人工核对。'
                        self.ledger.note(account.email, note)
                        self.announce(account.email, 'checked', f'{stage_name[stage]}检查完成：{note}')
                    except TaskIssue as exc:
                        note = str(exc)
                        if stage == 'mail':
                            value = 'blocked' if re.search(r'封禁|失效|无效|過期|过期', note) else 'error'
                            self.ledger.progress(account.email, mail=value)
                        elif stage == 'registration':
                            self.ledger.progress(account.email, registration='review')
                        elif stage == 'activation':
                            value = 'awaiting_email' if '等待新激活邮件超时' in note else 'review'
                            self.ledger.progress(account.email, activation=value)
                        else:
                            self.ledger.progress(account.email, login='failed' if '拒绝登录密码' in note else 'review')
                        self.ledger.note(account.email, note)
                        self.announce(account.email, 'checked', f'{stage_name[stage]}检查未完成：{note}')
                        if exc.halt_batch:
                            break
                    except Skipped:
                        self.announce(account.email, 'checked', '用户跳过此项检查。')
                    finally:
                        if task:
                            task.close()
                        self.current = None
                    if between_accounts:
                        between_accounts()
                    if index + 1 < len(accounts):
                        self.announce('', 'interval', f'等待 {interval:g} 秒后检查下一个账号。')
                        self.control.sleep(interval)
        except Cancelled:
            pass
        except Exception:
            self.runtime_error = True
            self.notify('', 'error', '阶段检查中断；请核对浏览器和任务状态。')
        finally:
            self.current = None
            self.activity = ''
            self.notify('', 'finished', '本轮阶段检查已结束。')

    def resume_human(self, account, password, timeout=300, defer_activation=False):
        """Run one selected CAPTCHA task and optionally queue activation for later."""
        row = self.ledger.get(account.email)
        if not row or row['status'] != 'human' or row['submitted_at']:
            return False
        self.current = account.email
        self.control.demo_continue.clear()
        task = None
        submitted = False
        try:
            with self.runtime_factory() as runtime:
                try:
                    self.update(account.email, 'human', '正在打开此账号的 TVB 注册页，请完成人机验证。')
                    task = runtime.task(account, self.control)
                    task.fill_registration(password, paced=True)
                    self.announce(account.email, 'human', '等待人工完成人机验证；完成后自动提交一次注册。')
                    deadline = time.monotonic() + timeout
                    while not task.captcha_ready():
                        self.control.checkpoint(getattr(task, 'tvb', None))
                        if time.monotonic() >= deadline:
                            self.update(account.email, 'human', '等待人机验证超时；点击验证入口可再次打开。')
                            return False
                        self.control.sleep(.5, getattr(task, 'tvb', None))
                    self.control.checkpoint(getattr(task, 'tvb', None))
                    self.ledger.claim_submission(account.email)
                    self.ledger.progress(account.email, registration='submitted')
                    self.announce(account.email, 'submitting', '人机验证已完成，正在提交一次 TVB 注册请求。')
                    task.submit()
                    self.ledger.progress(account.email, registration='confirmed', activation='awaiting_email')
                    self.update(account.email, 'awaiting_email', '注册页面已确认提交；正在关闭页面并排队检查激活。')
                    submitted = True
                finally:
                    if task:
                        task.close()
        except Skipped:
            self.update(account.email, 'human', '用户跳过本次人机验证；可点击入口再次继续。')
        except Cancelled:
            current = self.ledger.get(account.email)
            status = 'review' if current['submitted_at'] else 'human'
            self.update(account.email, status, '用户停止；保留当前进度，未重复提交。')
            raise
        except TaskIssue as exc:
            current = self.ledger.get(account.email)
            status = 'review' if current['submitted_at'] else 'human'
            self.update(account.email, status, str(exc))
            if exc.halt_batch:
                self.control.stop.set()
        except Exception:
            current = self.ledger.get(account.email)
            status = 'review' if current['submitted_at'] else 'human'
            self.update(account.email, status, '页面或连接异常；保留进度，未自动重试。')
        finally:
            self.current = None
        if submitted:
            if defer_activation:
                self.ledger.enqueue_job(account.email, 'activation')
                self.announce(account.email, 'activation_queued', '注册已提交；激活检查已排在注册任务后。')
            elif not self.control.stop.is_set():
                self.announce(account.email, 'activation_queued', '注册页面已关闭；正在串行检查激活邮件。')
                self.check([account], 'activation', password, interval=0)
        return submitted

    def queue_usable_mailboxes(self, accounts, between_accounts=None):
        """Check mailbox access and put usable, unsubmitted accounts in the human pool."""
        self.runtime_error = False
        self.batch_halted = False
        try:
            with ExitStack() as stack:
                runtime = None
                for account in accounts:
                    self.control.skip.clear()
                    self.control.checkpoint()
                    row = self.ledger.get(account.email)
                    if not row or row['submitted_at'] or row['status'] not in ('queued', 'failed', 'stopped'):
                        continue
                    self.current = account.email
                    task = None
                    try:
                        if row['mail_status'] != 'usable':
                            self.ledger.progress(account.email, mail='checking')
                            self.update(account.email, 'checking', '正在检查邮箱是否可用。')
                            if runtime is None:
                                runtime = stack.enter_context(self.runtime_factory())
                            task = runtime.task(account, self.control)
                            task.prepare_mail()
                            self.ledger.progress(account.email, mail='usable')
                        self.update(account.email, 'human', '邮箱可用，已进入成员领取池；尚未尝试 TVB 注册。')
                    except Skipped:
                        self.update(account.email, 'stopped', '已跳过本次邮箱检查。')
                    except Cancelled:
                        self.update(account.email, 'stopped', '已停止邮箱检查；可重新加入批次。')
                        raise
                    except TaskIssue as exc:
                        value = 'blocked' if re.search(r'封禁|失效|无效|過期|过期', str(exc)) else 'error'
                        self.ledger.progress(account.email, mail=value)
                        note = ('邮箱工具限制访问，已安排稍后重试。' if exc.halt_batch else str(exc))
                        self.update(account.email, 'failed', note)
                        if exc.halt_batch:
                            self.batch_halted = True
                            self.runtime_error = True
                            break
                    except Exception:
                        self.batch_halted = True
                        self.runtime_error = True
                        self.ledger.progress(account.email, mail='error')
                        self.update(account.email, 'failed', '邮箱页面或连接异常；整批已停止。')
                        self.notify('', 'error', '邮箱检查中断；详细异常已隐藏。')
                        break
                    finally:
                        if task:
                            task.close()
                        self.current = None
                    if between_accounts:
                        between_accounts()
        except Cancelled:
            pass
        except Exception:
            self.batch_halted = True
            self.runtime_error = True
            self.notify('', 'error', '邮箱检查无法启动；未继续处理整批。')
        finally:
            self.current = None
            self.activity = ''
            self.notify('', 'finished', '本轮邮箱检查与入池已结束。')

    def run(self, accounts, password, mode='new', timeout=180, interval=20,
            between_accounts=None, defer_activation=False):
        try:
            with self.runtime_factory() as runtime:
                for index, account in enumerate(accounts):
                    self.control.skip.clear()
                    self.control.demo_continue.clear()
                    self.control.checkpoint()
                    self.current = account.email
                    row = self.ledger.get(account.email)
                    if mode == 'new' and (row['submitted_at'] or row['status'] not in ('queued', 'failed', 'stopped')):
                        continue
                    if mode == 'activation' and (not row['submitted_at'] or row['status'] not in ('awaiting_email', 'review')
                                                 or row['mail_status'] != 'usable'
                                                 or row['registration_status'] != 'confirmed'):
                        continue
                    task, phase, advance_early = None, 'checking', False
                    try:
                        self.ledger.progress(account.email, mail='checking')
                        self.update(account.email, 'checking', '正在导入邮箱并检查收件箱及垃圾箱。')
                        task = runtime.task(account, self.control)
                        old, has_history = task.prepare_mail()
                        self.ledger.progress(account.email, mail='usable')
                        if mode == 'new':
                            if has_history:
                                self.ledger.progress(account.email, registration='existing', activation='review')
                                self.update(account.email, 'existing', '邮箱已有 TVB 注册确认邮件，未重复注册。')
                                continue
                            self.ledger.progress(account.email, registration='form_ready')
                            self.update(account.email, 'filling', '正在填写 TVB 注册资料。')
                            task.fill_registration(password)
                            if not task.captcha_ready():
                                self.ledger.progress(account.email, registration='captcha')
                                self.update(account.email, 'human', '待人机验证：已跳过此账号；点击账号旁的验证入口后继续。')
                                advance_early = True
                                continue
                            self.control.checkpoint()
                            stamp = self.ledger.claim_submission(account.email)
                            self.ledger.progress(account.email, registration='submitted')
                            phase = 'submitting'
                            self.announce(account.email, 'submitting', '正在提交 TVB 注册请求。')
                            task.submit()
                            self.ledger.progress(account.email, registration='confirmed')
                            if defer_activation:
                                self.ledger.progress(account.email, activation='awaiting_email')
                                self.update(account.email, 'awaiting_email',
                                            '注册已提交；激活检查已排在注册任务后。')
                                self.ledger.enqueue_job(account.email, 'activation')
                                advance_early = True
                                continue
                        else:
                            stamp, old = row['submitted_at'], set()
                        phase = 'awaiting_email'
                        self.ledger.progress(account.email, activation='awaiting_email')
                        self.update(account.email, phase, '正在等待激活邮件并检查收件箱及垃圾箱。')
                        link = task.wait_link(old, stamp, timeout)
                        self.ledger.progress(account.email, registration='confirmed')
                        phase = 'activating'
                        self.ledger.progress(account.email, activation='link_found')
                        self.update(account.email, phase, '已找到对应激活邮件，正在点击激活链接。')

                        def opened():
                            self.ledger.progress(account.email, activation='link_opened')
                            self.announce(account.email, 'activation_verifying',
                                          '激活链接已打开，正在验证激活结果。')

                        confirmed = task.activate(link, on_open=opened)
                        if confirmed:
                            source = getattr(runtime, 'verification_source', 'browser')
                            note = '演示模拟完成，不代表真实注册成功。' if source == 'demo' else '激活页面显示成功；登录检查已加入后台队列。'
                            self.ledger.progress(account.email, activation='activated')
                            self.ledger.set_followup([account.email], 'todo', '')
                            self.update(account.email, 'success', note, verified_by=source)
                            self.ledger.enqueue_login_followup(account.email)
                        else:
                            self.ledger.progress(account.email, activation='review')
                            self.update(account.email, 'review', '已打开激活链接，页面未明确显示成功；请核对激活结果。')
                            # Keep this page available until the user elects to move on.
                            self.announce(account.email, 'review', '等待人工核对激活结果，页面已保留。')
                            while True:
                                self.control.sleep(.5, getattr(task, 'tvb', None))
                    except Skipped:
                        current = self.ledger.get(account.email)
                        if current['status'] != 'success':
                            status = 'review' if current['submitted_at'] else 'stopped'
                            self.update(account.email, status, '用户跳过；有提交记录时不会自动重新注册。')
                    except Cancelled:
                        current = self.ledger.get(account.email)
                        status = ('awaiting_email' if phase == 'awaiting_email' else 'review') if current['submitted_at'] else 'stopped'
                        if current['status'] != 'success':
                            self.update(account.email, status, '用户停止；保留当前进度。')
                        raise
                    except TaskIssue as exc:
                        current = self.ledger.get(account.email)
                        status = ('awaiting_email' if phase == 'awaiting_email' else 'review') if current['submitted_at'] else 'failed'
                        if not current['submitted_at'] and phase == 'checking':
                            mail_state = 'blocked' if re.search(r'封禁|失效|无效|過期|过期', str(exc)) else 'error'
                            self.ledger.progress(account.email, mail=mail_state)
                        elif current['submitted_at'] and phase in ('submitting', 'activating', 'login_check'):
                            self.ledger.progress(account.email, activation='review')
                        elif current['submitted_at'] and phase == 'awaiting_email':
                            self.ledger.progress(account.email, activation='awaiting_email')
                            if ('等待新激活邮件超时' in str(exc)
                                    and current['registration_status'] == 'confirmed'):
                                self.ledger.enqueue_job(account.email, 'activation')
                        elif not current['submitted_at']:
                            self.ledger.progress(account.email, registration='failed')
                        self.update(account.email, status, str(exc))
                        if exc.halt_batch:
                            break
                    except Exception:
                        current = self.ledger.get(account.email)
                        if current['submitted_at']:
                            self.ledger.progress(account.email, activation='review')
                        elif phase == 'checking':
                            self.ledger.progress(account.email, mail='error')
                        else:
                            self.ledger.progress(account.email, registration='failed')
                        self.update(account.email, 'review' if current['submitted_at'] else 'failed',
                                    '页面结构、连接或程序异常；已停止整批，未自动重试。')
                        # Exception details can include fill values, so never expose raw errors.
                        self.notify('', 'error', '请查看任务记录；详细异常已隐藏，整批已停止。')
                        break
                    finally:
                        if task:
                            task.close()
                        self.current = None
                        if advance_early:
                            if between_accounts:
                                between_accounts()
                            if index + 1 < len(accounts):
                                self.announce('', 'interval', f'等待 {interval:g} 秒后处理下一个账号。')
                                self.control.sleep(interval)
                    if between_accounts:
                        between_accounts()
                    if index + 1 < len(accounts):
                        self.control.skip.clear()
                        self.announce('', 'interval', f'等待 {interval:g} 秒后处理下一个账号。')
                        self.control.sleep(interval)
        except Cancelled:
            pass
        except Exception:
            self.notify('', 'error', '浏览器无法启动或任务状态无法保存。请检查安装和目录权限。')
        finally:
            self.current = None
            self.activity = ''
            password = None
            self.notify('', 'finished', '本轮任务已结束。')


class DemoRuntime:
    """No third-party connections; explicitly labelled UI preview mode."""
    verification_source = 'demo'
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def task(self, account, control):
        return DemoTask(control)


class DemoTask:
    def __init__(self, control):
        self.control = control

    def close(self):
        pass

    def prepare_mail(self):
        self.control.sleep(.2)
        return set(), False

    def fill_registration(self, password, paced=False):
        self.control.sleep(.2)

    def captcha_ready(self):
        self.control.checkpoint()
        return self.control.demo_continue.is_set()

    def submit(self):
        self.control.sleep(.2)

    def wait_link(self, old, stamp, timeout):
        self.control.sleep(.2)
        return 'https://id.tvb.com/tc/email/verify/DEMO_ONLY'

    def activate(self, link, on_open=None):
        if on_open:
            on_open()
        self.control.sleep(.2)
        return True

    def check_login(self, password, on_step=None):
        if on_step:
            on_step('登录页已打开，正在填写邮箱和密码。')
        self.control.sleep(.2)
        if on_step:
            on_step('已提交登录，正在判断 TVB 页面结果。')
        return True
