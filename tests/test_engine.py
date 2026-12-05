import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from automation import BrowserTask, Engine, LOGIN_URL, MAIL_URL, TaskIssue, guard
from core import Ledger, now, parse_accounts


class FakeTask:
    def __init__(self, runtime, account, control):
        self.runtime, self.account, self.control = runtime, account, control

    def close(self):
        self.runtime.closed += 1

    def prepare_mail(self):
        if self.runtime.issue:
            raise self.runtime.issue
        return {'https://id.tvb.com/tc/email/verify/old'}, self.runtime.history

    def fill_registration(self, password, paced=False):
        pass

    def captcha_ready(self):
        self.control.checkpoint()
        return self.runtime.captcha.is_set()

    def submit(self):
        self.runtime.submissions += 1
        if self.runtime.submission_error:
            raise TaskIssue('提交结果不明。')

    def wait_link(self, old, stamp, timeout):
        self.runtime.wait_calls.append((old, stamp))
        if self.runtime.mail_error:
            raise TaskIssue('邮件等待超时。')
        return 'https://id.tvb.com/tc/email/verify/new'

    def activate(self, link, on_open=None):
        self.runtime.activations += 1
        if on_open:
            on_open()
        return self.runtime.activation_confirmed

    def check_login(self, password, on_step=None):
        self.runtime.logins += 1
        if self.runtime.login_issue:
            raise self.runtime.login_issue
        return self.runtime.login_confirmed


class FakeRuntime:
    def __init__(self):
        self.captcha = threading.Event()
        self.captcha.set()
        self.submissions = self.activations = self.closed = 0
        self.logins = 0
        self.wait_calls = []
        self.issue = None
        self.history = self.submission_error = self.mail_error = False
        self.activation_confirmed = True
        self.login_confirmed = True
        self.login_issue = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def task(self, account, control):
        return FakeTask(self, account, control)


class LoginRedirectTests(unittest.TestCase):
    def test_tvb_login_success_path_confirms_login(self):
        task = BrowserTask.__new__(BrowserTask)
        task.account = SimpleNamespace(email='person@example.com')
        task.control = Mock()
        task.tvb = Mock(url=LOGIN_URL)
        task.tvb.locator.return_value.count.return_value = 0
        task.tvb.locator.return_value.click.side_effect = lambda: setattr(
            task.tvb, 'url', 'https://id.tvb.com/tc/loginSuccess')
        steps = []
        with patch('automation.guard', return_value=''):
            self.assertTrue(task.check_login('password', on_step=steps.append))
        self.assertIn('已跳转到 TVB 登录成功页，确认登录成功。', steps)

    def test_tvb_main_site_redirect_confirms_login_without_logout_button(self):
        task = BrowserTask.__new__(BrowserTask)
        task.account = SimpleNamespace(email='person@example.com')
        task.control = Mock()
        task.tvb = Mock(url=LOGIN_URL)
        task.tvb.locator.return_value.count.return_value = 0
        task.tvb.locator.return_value.click.side_effect = lambda: setattr(
            task.tvb, 'url', 'https://www.tvb.com/')
        steps = []
        with patch('automation.guard', return_value='TVB 首頁'):
            self.assertTrue(task.check_login('password', on_step=steps.append))
        self.assertIn('已跳转到 TVB 页面，确认登录成功。', steps)

    def test_unrelated_redirect_does_not_confirm_login(self):
        task = BrowserTask.__new__(BrowserTask)
        task.account = SimpleNamespace(email='person@example.com')
        task.control = Mock()
        task.tvb = Mock(url=LOGIN_URL)
        task.tvb.locator.return_value.count.return_value = 0
        task.tvb.locator.return_value.click.side_effect = lambda: setattr(
            task.tvb, 'url', 'https://www.tvb.com.example.org/')
        with patch('automation.guard', return_value='其他页面'):
            self.assertFalse(task.check_login('password'))

    def test_similar_identity_path_does_not_confirm_login(self):
        task = BrowserTask.__new__(BrowserTask)
        task.account = SimpleNamespace(email='person@example.com')
        task.control = Mock()
        task.tvb = Mock(url=LOGIN_URL)
        task.tvb.locator.return_value.count.return_value = 0
        task.tvb.locator.return_value.click.side_effect = lambda: setattr(
            task.tvb, 'url', 'https://id.tvb.com/tc/loginSuccessFake')
        task.tvb.get_by_role.return_value.all.return_value = []
        with patch('automation.guard', return_value='其他页面'):
            self.assertFalse(task.check_login('password'))


class GuardTests(unittest.TestCase):
    def test_mail_preview_does_not_trigger_site_limit(self):
        page = Mock(url=MAIL_URL)
        page.locator.return_value.inner_text.return_value = '收件箱 Access denied'
        page.locator.return_value.evaluate.return_value = '收件箱 导入邮箱 刷新邮件'
        self.assertEqual(guard(page), '收件箱 Access denied')

    def test_real_mail_page_error_still_stops_batch(self):
        page = Mock(url=MAIL_URL)
        page.locator.return_value.inner_text.return_value = 'Access denied'
        page.locator.return_value.evaluate.return_value = 'Access denied'
        with self.assertRaises(TaskIssue) as context:
            guard(page)
        self.assertTrue(context.exception.halt_batch)

class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(Path(self.temp.name)/'tasks.db')
        self.accounts, _ = parse_accounts('\n'.join(f'p{i}@example.com----SECRET----00000000-0000-0000-0000-000000000001----TOKEN' for i in range(2)))
        self.ledger.add(self.accounts)
        self.runtime = FakeRuntime()
        self.events = []
        self.engine = Engine(self.ledger, lambda *x:self.events.append(x), lambda:self.runtime)
        self.thread = None

    def tearDown(self):
        if self.thread and self.thread.is_alive():
            self.engine.control.stop.set()
            self.engine.control.pause.clear()
            self.thread.join(3)
        self.ledger.close()
        self.temp.cleanup()

    def run_sync(self, accounts=None, mode='new'):
        self.engine.run(accounts or self.accounts, 'Example123', mode=mode, interval=0)

    def wait_status(self, status):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.ledger.get(self.accounts[0].email)['status'] == status:
                return
            time.sleep(.01)
        self.fail('State not reached: '+status)

    def test_complete_queue_and_no_double_submit(self):
        self.run_sync()
        self.assertEqual(self.runtime.submissions, 2)
        self.assertTrue(all(r['status']=='success' for r in self.ledger.rows()))
        self.assertTrue(all(r['mail_status']=='usable' for r in self.ledger.rows()))
        self.assertTrue(all(r['registration_status']=='confirmed' for r in self.ledger.rows()))
        self.assertTrue(all(r['activation_status']=='activated' for r in self.ledger.rows()))
        self.assertTrue(all(r['followup_status']=='todo' for r in self.ledger.rows()))
        self.run_sync()
        self.assertEqual(self.runtime.submissions, 2)

    def test_registration_batch_queues_activation_after_all_registrations(self):
        self.engine.run(self.accounts, 'Example123', interval=0, defer_activation=True)
        self.assertEqual(self.runtime.submissions, 2)
        self.assertEqual(self.runtime.activations, 0)
        self.assertTrue(all(row['status'] == 'awaiting_email' for row in self.ledger.rows()))
        self.assertEqual([item['kind'] for item in self.ledger.queue_snapshot()['waiting']],
                         ['activation', 'activation'])

    def test_batch_mail_check_puts_usable_accounts_in_pool_without_registering(self):
        self.runtime.history = True
        self.engine.queue_usable_mailboxes(self.accounts)
        self.assertEqual(self.runtime.submissions, 0)
        self.assertEqual(self.runtime.activations, 0)
        self.assertEqual(self.runtime.closed, 2)
        self.assertTrue(all(row['status'] == 'human' and row['mail_status'] == 'usable'
                            and row['registration_status'] == 'not_started'
                            and row['submitted_at'] is None for row in self.ledger.rows()))
        self.assertFalse(any(event[1] == 'interval' for event in self.events))

    def test_batch_uses_saved_usable_status_without_opening_browser(self):
        self.ledger.progress(self.accounts[0].email, mail='usable')
        self.engine.runtime_factory = lambda: (_ for _ in ()).throw(AssertionError('browser opened'))
        self.engine.queue_usable_mailboxes([self.accounts[0]])
        self.assertEqual(self.ledger.get(self.accounts[0].email)['status'], 'human')

    def test_unusable_mailbox_never_enters_pool(self):
        self.runtime.issue = TaskIssue('邮箱封禁。')
        self.engine.queue_usable_mailboxes(self.accounts)
        self.assertEqual(len(self.ledger.human_candidates()), 0)
        self.assertTrue(all(row['status'] == 'failed' and row['mail_status'] == 'blocked'
                            for row in self.ledger.rows()))

    def test_local_human_submission_can_queue_activation(self):
        self.runtime.captcha.clear()
        self.run_sync([self.accounts[0]])
        self.runtime.captcha.set()
        self.assertTrue(self.engine.resume_human(self.accounts[0], 'Example123',
                                                 timeout=1, defer_activation=True))
        self.assertEqual(self.ledger.get(self.accounts[0].email)['status'], 'awaiting_email')
        self.assertEqual(self.runtime.activations, 0)
        self.assertEqual(self.ledger.queue_snapshot()['waiting'][0]['kind'], 'activation')

    def test_activation_check_syncs_previously_confirmed_status(self):
        account = self.accounts[0]
        self.ledger.set(account.email, 'review', submitted_at=now(), verified_by='user')
        self.ledger.progress(account.email, mail='usable', registration='confirmed',
                             activation='activated')
        self.engine.check([account], 'activation', 'Example123', interval=0)
        row = self.ledger.get(account.email)
        self.assertEqual((row['status'], row['activation_status'], row['followup_status'],
                          row['verified_by']), ('success', 'activated', 'todo', 'user'))

    def test_mail_precheck_failure_never_submits(self):
        self.runtime.issue = TaskIssue('邮箱封禁。')
        self.run_sync()
        self.assertEqual(self.runtime.submissions, 0)
        self.assertTrue(all(r['status']=='failed' for r in self.ledger.rows()))
        self.assertTrue(all(r['mail_status']=='blocked' for r in self.ledger.rows()))

    def test_site_block_stops_whole_batch(self):
        self.runtime.issue = TaskIssue('网站限制请求。', halt_batch=True)
        self.run_sync()
        self.assertEqual(self.ledger.get(self.accounts[1].email)['status'], 'queued')
        self.assertEqual(self.runtime.closed, 1)

    def test_existing_mail_is_not_registered_again(self):
        self.runtime.history = True
        self.run_sync()
        self.assertEqual(self.runtime.submissions, 0)
        self.assertTrue(all(r['status']=='existing' for r in self.ledger.rows()))

    def test_uncertain_submit_is_never_retried(self):
        self.runtime.submission_error = True
        self.run_sync([self.accounts[0]])
        self.assertEqual(self.ledger.get(self.accounts[0].email)['status'], 'review')
        self.assertEqual(self.ledger.get(self.accounts[0].email)['registration_status'], 'submitted')
        self.run_sync([self.accounts[0]])
        self.assertEqual(self.runtime.submissions, 1)

    def test_stage_check_logs_its_current_action(self):
        self.engine.check([self.accounts[0]], 'registration', 'Example123', interval=0)
        messages = [event[2] for event in self.events]
        self.assertTrue(any('正在检查邮箱内的 TVB 注册记录' in message for message in messages))
        self.assertTrue(any('注册检查完成' in message for message in messages))
        self.assertEqual(self.ledger.get(self.accounts[0].email)['registration_status'], 'review')
        self.assertEqual(self.engine.activity, '')

    def test_activation_check_clicks_and_verifies_after_finding_mail(self):
        email = self.accounts[0].email
        with self.ledger.lock, self.ledger.db:
            self.ledger.db.execute('''UPDATE tasks SET status='awaiting_email',mail_status='usable',
                registration_status='confirmed',activation_status='awaiting_email',submitted_at=?
                WHERE email=?''', (now(), email))
        self.engine.check([self.accounts[0]], 'activation', 'Example123', interval=0)
        row = self.ledger.get(email)
        self.assertEqual(row['activation_status'], 'activated')
        self.assertEqual(row['login_status'], 'unknown')
        self.assertEqual(self.runtime.activations, 1)
        self.assertEqual(self.runtime.logins, 0)
        self.assertEqual([item['kind'] for item in self.ledger.queue_snapshot()['waiting']], ['login'])
        self.assertEqual(row['followup_status'], 'todo')
        self.assertTrue(any(event[1] == 'activation_link_found' for event in self.events))
        self.assertTrue(any(event[1] == 'activation_verifying' for event in self.events))

    def test_activation_login_failure_keeps_activation_confirmed(self):
        email = self.accounts[0].email
        with self.ledger.lock, self.ledger.db:
            self.ledger.db.execute('''UPDATE tasks SET status='awaiting_email',mail_status='usable',
                registration_status='confirmed',activation_status='awaiting_email',submitted_at=?
                WHERE email=?''', (now(), email))
        self.runtime.login_issue = TaskIssue('TVB 拒绝登录密码；未自动重试。')
        self.engine.check([self.accounts[0]], 'activation', 'Example123', interval=0)
        self.engine.check([self.accounts[0]], 'login', 'Example123', interval=0)
        row = self.ledger.get(email)
        self.assertEqual((row['status'], row['activation_status'], row['login_status']),
                         ('success', 'activated', 'failed'))

    def test_existing_activation_checks_login_without_reopening_mail(self):
        email = self.accounts[0].email
        with self.ledger.lock, self.ledger.db:
            self.ledger.db.execute('''UPDATE tasks SET status='success',mail_status='usable',
                registration_status='confirmed',activation_status='activated'
                WHERE email=?''', (email,))
        self.runtime.issue = TaskIssue('Mail should not open')
        self.engine.check([self.accounts[0]], 'activation', 'Example123', interval=0)
        self.assertEqual([item['kind'] for item in self.ledger.queue_snapshot()['waiting']], ['login'])
        self.assertEqual(self.runtime.logins, 0)
        self.engine.check([self.accounts[0]], 'login', 'Example123', interval=0)
        self.assertEqual(self.ledger.get(email)['login_status'], 'success')
        self.assertEqual(self.runtime.logins, 1)

    def test_discovered_existing_registration_queues_activation(self):
        email = self.accounts[0].email
        self.runtime.history = True
        self.engine.check([self.accounts[0]], 'registration', 'Example123', interval=0)
        row = self.ledger.get(email)
        self.assertEqual((row['registration_status'], row['activation_status']),
                         ('existing', 'awaiting_email'))
        self.assertEqual(self.ledger.queue_snapshot()['waiting'][0]['kind'], 'activation')

    def test_resume_activation_without_registration(self):
        self.runtime.mail_error = True
        self.run_sync([self.accounts[0]])
        row = self.ledger.get(self.accounts[0].email)
        self.assertEqual(row['status'], 'awaiting_email')
        stamp = row['submitted_at']
        self.runtime.mail_error = False
        self.run_sync([self.accounts[0]], mode='activation')
        self.assertEqual(self.runtime.submissions, 1)
        self.assertEqual(self.runtime.wait_calls[-1], (set(),stamp))
        self.assertEqual(self.ledger.get(self.accounts[0].email)['status'], 'success')

    def test_captcha_skips_account_and_resumes_only_selected_account(self):
        self.runtime.captcha.clear()
        self.run_sync()
        self.assertTrue(all(row['status'] == 'human' for row in self.ledger.rows()))
        self.assertEqual(self.runtime.submissions, 0)
        self.assertTrue(any('已跳过此账号' in event[2] for event in self.events))
        self.runtime.captcha.set()
        self.assertTrue(self.engine.resume_human(self.accounts[0], 'Example123', timeout=1))
        self.assertEqual(self.runtime.submissions, 1)
        self.assertEqual(self.ledger.get(self.accounts[0].email)['status'], 'success')
        self.assertEqual(self.ledger.get(self.accounts[1].email)['status'], 'human')
        self.assertFalse(self.engine.resume_human(self.accounts[0], 'Example123', timeout=1))
        self.assertEqual(self.runtime.submissions, 1)

    def test_human_verification_timeout_keeps_account_pending(self):
        self.runtime.captcha.clear()
        self.run_sync([self.accounts[0]])
        self.assertFalse(self.engine.resume_human(self.accounts[0], 'Example123', timeout=.05))
        row = self.ledger.get(self.accounts[0].email)
        self.assertEqual(row['status'], 'human')
        self.assertIsNone(row['submitted_at'])
        self.assertEqual(self.runtime.submissions, 0)

    def test_open_activation_is_not_success(self):
        self.runtime.activation_confirmed = False
        self.thread = threading.Thread(target=self.run_sync, args=([self.accounts[0]],))
        self.thread.start()
        self.wait_status('review')
        self.assertNotEqual(self.ledger.get(self.accounts[0].email)['status'], 'success')
        self.engine.control.skip.set()
        self.thread.join(3)
        self.assertEqual(self.ledger.get(self.accounts[0].email)['status'], 'review')

    def test_user_confirmation_is_preserved_on_skip(self):
        self.runtime.activation_confirmed = False
        self.thread = threading.Thread(target=self.run_sync, args=([self.accounts[0]],))
        self.thread.start()
        self.wait_status('review')
        self.ledger.set(self.accounts[0].email, 'success', '用户确认', verified_by='user')
        self.engine.control.skip.set()
        self.thread.join(3)
        row = self.ledger.get(self.accounts[0].email)
        self.assertEqual((row['status'],row['verified_by']), ('success','user'))


if __name__ == '__main__':
    unittest.main()
