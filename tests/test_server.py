import http.client
import gzip
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from pathlib import Path

from app import HumanAPIHandler, Server, Service, local_origin
from automation import TaskIssue
from core import Ledger, now, parse_accounts

ROW = 'test@example.com----PRIVATE_MAIL_PASSWORD----00000000-0000-0000-0000-000000000001----PRIVATE_TOKEN'


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(Path(self.temp.name)/'state.db')
        self.service = Service(self.ledger, demo=True)
        self.server = Server(('127.0.0.1', 0), self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        if self.service.running():
            self.service.action('stop', {})
            if self.service.worker:
                self.service.worker.join(3)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.service.close()
        if self.server.service is not self.service:
            self.server.service.close()
        self.ledger.close()
        self.temp.cleanup()

    def request(self, path, payload=None, token=True, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        h = {'X-App-Token':self.server.token} if token else {}
        if headers:
            h.update(headers)
        body = None
        if payload is not None:
            body = json.dumps(payload)
            h['Content-Type'] = 'application/json'
        connection.request('POST' if body else 'GET', path, body, h)
        response = connection.getresponse()
        raw, status, result_headers = response.read(), response.status, dict(response.getheaders())
        if result_headers.get('Content-Encoding') == 'gzip':
            raw = gzip.decompress(raw)
        data = raw.decode()
        connection.close()
        return status, data, result_headers

    def test_local_admin_direct_access_and_origin_host_checks(self):
        self.assertEqual(self.request('/api/state', token=False)[0], 200)
        self.assertEqual(self.request('/api/import', {'text':ROW}, token=False)[0], 200)
        self.assertEqual(self.request('/api/state', headers={'Origin':'https://evil.test'})[0], 403)
        self.assertEqual(self.request('/api/state', headers={'Host':'evil.test'})[0], 403)
        self.assertEqual(self.request('/api/state', token=False,
                                      headers={'Sec-Fetch-Site':'cross-site'})[0], 403)
        self.assertEqual(self.request('/api/import', {'text':ROW}, token=False,
                                      headers={'Sec-Fetch-Site':'cross-site'})[0], 403)
        self.assertEqual(self.request('/api/state')[0], 200)

    def test_public_listener_opens_dashboard_and_member_verification(self):
        origin = 'https://tvb-mail.example.test'
        public = Server(('127.0.0.1', 0), self.service, origin, HumanAPIHandler)
        thread = threading.Thread(target=public.serve_forever, daemon=True)
        thread.start()

        def request(path, payload=None, cookie=None, host='tvb-mail.example.test'):
            connection = http.client.HTTPConnection('127.0.0.1', public.server_port, timeout=3)
            headers = {'Host':host, 'Origin':origin}
            if cookie:
                headers['Cookie'] = cookie
            body = None if payload is None else json.dumps(payload)
            if body is not None:
                headers['Content-Type'] = 'application/json'
            connection.request('POST' if body is not None else 'GET', path, body, headers)
            response = connection.getresponse()
            result = response.status, response.read().decode(), dict(response.getheaders())
            connection.close()
            return result

        try:
            self.ledger.add_operator('helper', 'long-test-password')
            self.assertEqual(request('/')[0], 404)
            self.assertEqual(request('/api/state')[0], 200)
            self.assertEqual(request('/api/queue')[0], 200)
            self.assertEqual(request('/api/import', {'text':ROW})[0], 200)
            self.assertEqual(request('/api/admin/login', {'key':'wrong'})[0], 404)
            self.assertEqual(request('/api/shutdown', {})[0], 404)
            self.assertEqual(request('/api/human/demo-complete', {})[0], 404)
            self.assertEqual(request('/api/human/list')[0], 401)
            self.assertEqual(request('/api/human/input', {})[0], 401)
            self.assertEqual(request('/api/human/manual/current')[0], 401)
            self.assertEqual(request('/api/human/manual/stats')[0], 401)
            self.assertEqual(request('/api/human/logout', {})[0], 200)
            self.assertEqual(request('/api/human/manual/current', host='evil.test')[0], 403)
            status, _, guest_headers = request('/api/human/guest', {})
            self.assertEqual(status, 200)
            guest_cookie = guest_headers['Set-Cookie'].split(';', 1)[0]
            self.assertIn('HttpOnly', guest_headers['Set-Cookie'])
            self.assertEqual(request('/api/human/list', cookie=guest_cookie)[0], 200)
            self.assertEqual(request('/api/human/manual/current', cookie=guest_cookie)[0], 401)
            status, _, headers = request('/api/human/login',
                                         {'name':'helper', 'password':'long-test-password'})
            self.assertEqual(status, 200)
            self.assertIn('Secure', headers['Set-Cookie'])
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            self.assertEqual(request('/api/human/manual/current', cookie=cookie)[0], 200)
            self.assertEqual(json.loads(request('/api/human/manual/stats', cookie=cookie)[1])['completed'], 0)
            self.assertEqual(request('/api/human/list', cookie=cookie)[0], 200)
            self.assertEqual(request('/api/state', cookie=cookie)[0], 200)
            self.ledger.set('test@example.com', 'human', '待人机验证')
            self.ledger.progress('test@example.com', mail='usable')
            status, body, _ = request('/api/human/claim', {'email':'test@example.com'}, cookie=guest_cookie)
            self.assertEqual(status, 200)
            browser_claim = json.loads(body)['claim']
            self.assertEqual(json.loads(request('/api/human/current', cookie=guest_cookie)[1])['claim']['claim_id'],
                             browser_claim['claim_id'])
            self.assertIsNone(json.loads(request('/api/human/current', cookie=cookie)[1])['claim'])
            self.assertEqual(request('/api/human/frame/'+browser_claim['claim_id'], cookie=guest_cookie)[0], 204)
            self.assertEqual(request('/api/human/input',
                                     {'claim_id':browser_claim['claim_id'],
                                      'command':{'type':'click','x':1,'y':1}}, cookie=cookie)[0], 400)
            self.assertEqual(request('/api/human/release',
                                     {'claim_id':browser_claim['claim_id']}, cookie=guest_cookie)[0], 200)
            status, body, _ = request('/api/human/manual/claim', {}, cookie=cookie)
            self.assertEqual(status, 200)
            self.assertNotIn('PRIVATE_MAIL_PASSWORD', body)
            self.assertNotIn('PRIVATE_TOKEN', body)
            claim = json.loads(body)['claim']
            self.assertEqual(claim['number'], 1)
            self.assertEqual(claim['password'], 'Chilam0827')
            status, body, _ = request('/api/human/manual/next',
                                      {'claim_id':claim['claim_id']}, cookie=cookie)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['completed_email'], 'test@example.com')
            self.assertEqual(self.service.snapshot()['members'][0]['completed'], 1)
            self.assertEqual(json.loads(request('/api/human/manual/stats', cookie=cookie)[1])['completed'], 1)
            self.assertEqual(request('/api/human/logout', {}, cookie=cookie)[0], 200)
            self.assertEqual(request('/api/human/manual/current', cookie=cookie)[0], 401)
        finally:
            public.shutdown()
            public.server_close()
            thread.join(2)

    def test_local_origin_for_ssh_tunnel(self):
        origin = local_origin('http://tvb-mail.localhost:18765/')
        self.assertEqual(origin, 'http://tvb-mail.localhost:18765')
        for invalid in ('https://tvb-mail.localhost:18765', 'http://example.com:18765',
                        'http://tvb-mail.localhost', 'http://tvb-mail.localhost:18765/other',
                        'http://user@tvb-mail.localhost:18765'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                local_origin(invalid)
        self.server.origin = origin
        good = {'Host':'tvb-mail.localhost:18765', 'Origin':origin}
        self.assertEqual(self.request('/api/state', headers=good)[0], 200)
        self.assertEqual(self.request('/api/state')[0], 403)
        self.assertEqual(self.request('/api/state', headers={**good, 'Origin':'http://evil.test'})[0], 403)

    def test_import_snapshot_and_export_do_not_leak_credentials(self):
        self.assertEqual(self.request('/api/import', {'text':ROW})[0], 200)
        self.server.service = Service(self.ledger, demo=True)
        self.assertTrue(self.server.service.snapshot()['rows'][0]['credential_loaded'])
        self.assertEqual(self.server.service.snapshot()['rows'][0]['number'], 1)
        self.assertEqual(self.request('/api/queue')[0], 200)
        for path in ('/api/state', '/api/export'):
            status, body, headers = self.request(path)
            self.assertEqual(status, 200)
            self.assertNotIn('PRIVATE_MAIL_PASSWORD', body)
            self.assertNotIn('PRIVATE_TOKEN', body)
            self.assertIn('test@example.com', body)
            self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(self.request('/api/action', {'action':'clear_credentials'})[0], 200)
        self.server.service = Service(self.ledger, demo=True)
        self.assertFalse(self.server.service.snapshot()['rows'][0]['credential_loaded'])

    def test_large_state_response_uses_gzip_when_requested(self):
        text = '\n'.join(ROW.replace('test@example.com', f'u{i}@example.com')
                         for i in range(200))
        self.assertEqual(self.request('/api/import', {'text':text})[0], 200)
        status, body, headers = self.request('/api/state', headers={'Accept-Encoding':'gzip'})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get('Content-Encoding'), 'gzip')
        self.assertEqual(len(json.loads(body)['rows']), 200)
        self.assertLess(int(headers['Content-Length']), len(body.encode()))

    def test_start_requires_explicit_ack_and_valid_settings(self):
        self.request('/api/import', {'text':ROW})
        self.assertEqual(self.request('/api/start', {})[0], 400)
        self.assertEqual(self.request('/api/start', {'authorized':True,'timeout':0})[0], 400)

    def test_saved_progress_needs_credentials_reimported(self):
        accounts, _ = parse_accounts(ROW)
        self.ledger.add(accounts)
        status, body, _ = self.request('/api/start', {'authorized':True})
        self.assertEqual(status, 400)
        self.assertIn('请导入完整的', body)

    def test_selected_stage_checks_update_separate_columns(self):
        self.request('/api/import', {'text':ROW})
        self.assertEqual(self.request('/api/check', {'stage':'mail','emails':[]})[0], 400)
        for stage, column, expected in (
            ('mail', 'mail_status', 'usable'),
            ('registration', 'registration_status', 'review'),
            ('activation', 'activation_status', 'not_started'),
            ('login', 'login_status', 'unknown'),
        ):
            status, body, _ = self.request('/api/check', {'stage':stage,'emails':['test@example.com']})
            self.assertEqual(status, 200)
            result = json.loads(body)
            self.assertEqual((result['count'], result['skipped']),
                             (1, 0) if stage in ('mail', 'registration') else (0, 1))
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and self.ledger.get('test@example.com')[column] != expected:
                time.sleep(.03)
            self.assertEqual(self.ledger.get('test@example.com')[column], expected)
        row = self.ledger.get('test@example.com')
        self.assertIsNone(row['submitted_at'])
        self.assertEqual(row['status'], 'queued')
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and any(
                self.ledger.job_counts().get(state, 0) for state in ('queued', 'running')):
            time.sleep(.03)
        self.assertFalse(any(e['status']=='checking_login' for e in self.service.events))

    def test_check_only_queues_requested_stage_and_skips_unready_accounts(self):
        second = ROW.replace('test@example.com', 'other@example.com')
        self.request('/api/import', {'text': ROW + '\n' + second})
        self.ledger.progress('test@example.com', mail='usable', registration='confirmed',
                             activation='activated')
        status, body, _ = self.request('/api/check',
            {'stage':'login','emails':['test@example.com','other@example.com']})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body),
                         {'ok':True, 'count':1, 'skipped':1, 'already_confirmed':0})
        jobs = self.ledger.db.execute('SELECT email,kind FROM jobs').fetchall()
        self.assertEqual([(row['email'], row['kind']) for row in jobs],
                         [('test@example.com', 'login')])
        self.assertEqual(self.ledger.get('other@example.com')['login_status'], 'unknown')

    def test_activation_check_uses_saved_confirmation_without_browser_job(self):
        self.request('/api/import', {'text':ROW})
        email = 'test@example.com'
        self.ledger.set(email, 'review', submitted_at=now(), verified_by='user')
        self.ledger.progress(email, mail='usable', registration='existing',
                             activation='activated')
        status, body, _ = self.request('/api/check',
            {'stage':'activation','emails':[email]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body),
                         {'ok':True, 'count':0, 'skipped':0, 'already_confirmed':1})
        row = self.ledger.get(email)
        self.assertEqual((row['status'], row['registration_status'], row['followup_status']),
                         ('success', 'confirmed', 'todo'))
        self.assertIsNone(self.ledger.db.execute(
            "SELECT 1 FROM jobs WHERE kind='activation'").fetchone())

    def test_queued_check_is_removed_if_saved_prerequisites_are_incomplete(self):
        self.request('/api/import', {'text':ROW})
        self.ledger.enqueue_job('test@example.com', 'login')
        self.service.jobs_wake.set()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and self.ledger.db.execute(
                "SELECT 1 FROM jobs WHERE kind='login'").fetchone():
            time.sleep(.03)
        self.assertIsNone(self.ledger.db.execute(
            "SELECT 1 FROM jobs WHERE kind='login'").fetchone())
        self.assertEqual(self.ledger.job_counts().get('review', 0), 0)

    def test_login_check_waits_for_confirmed_activation(self):
        self.request('/api/import', {'text':ROW})
        self.ledger.progress('test@example.com', mail='usable', registration='confirmed',
                             activation='activated')
        self.assertEqual(self.request('/api/check',
            {'stage':'login','emails':['test@example.com']})[0], 200)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and self.ledger.get('test@example.com')['login_status'] != 'success':
            time.sleep(.03)
        self.assertEqual(self.ledger.get('test@example.com')['login_status'], 'success')
        messages = [event['message'] for event in self.service.events
                    if event['email'] == 'test@example.com']
        self.assertTrue(any('正在填写邮箱和密码' in message for message in messages))
        self.assertTrue(any('正在判断 TVB 页面结果' in message for message in messages))

    def test_interrupted_login_check_resets_status_and_keeps_review_result(self):
        self.request('/api/import', {'text':ROW})
        email = 'test@example.com'
        self.ledger.progress(email, mail='usable', registration='confirmed', activation='activated')

        def interrupted_check(engine, accounts, stage, password, interval=0, activation_timeout=30):
            self.assertEqual(stage, 'login')
            self.ledger.progress(email, login='checking')
            engine.runtime_error = True

        with patch('app.Engine.check', autospec=True, side_effect=interrupted_check):
            self.ledger.enqueue_job(email, 'login')
            self.service.jobs_wake.set()
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and self.ledger.get(email)['login_status'] != 'review':
                time.sleep(.03)
        row = self.ledger.get(email)
        self.assertEqual(row['login_status'], 'review')
        self.assertIn('登录检查中断', row['note'])
        self.assertEqual(self.ledger.job_counts().get('review'), 1)

    def test_old_activation_submission_stays_queued_without_age_limit(self):
        self.request('/api/import', {'text':ROW})
        email = 'test@example.com'
        old = (datetime.now(timezone(timedelta(hours=8))) - timedelta(hours=1)).isoformat()
        with self.ledger.lock, self.ledger.db:
            self.ledger.db.execute('''UPDATE tasks SET status='awaiting_email',mail_status='usable',
                registration_status='confirmed',activation_status='awaiting_email',submitted_at=?
                WHERE email=?''', (old, email))
        with patch('app.Engine.check') as check:
            self.ledger.enqueue_job(email, 'activation')
            self.service.jobs_wake.set()
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                job = self.ledger.db.execute(
                    "SELECT state,attempts FROM jobs WHERE email=? AND kind='activation'", (email,)).fetchone()
                if job['state'] == 'queued' and job['attempts'] == 1:
                    break
                time.sleep(.03)
            check.assert_called_once()
        row = self.ledger.get(email)
        self.assertEqual(job['state'], 'queued')
        self.assertEqual(row['status'], 'awaiting_email')
        self.assertEqual(row['registration_status'], 'confirmed')
        self.assertEqual(row['activation_status'], 'awaiting_email')
        self.assertEqual(row['submitted_at'], old)
        self.assertEqual(len(self.ledger.human_candidates()), 0)

    def test_unconfirmed_opened_activation_link_stays_in_retry_queue(self):
        self.request('/api/import', {'text':ROW})
        email = 'test@example.com'
        stamp = datetime.now(timezone(timedelta(hours=8))).isoformat()
        with self.ledger.lock, self.ledger.db:
            self.ledger.db.execute('''UPDATE tasks SET status='awaiting_email',mail_status='usable',
                registration_status='confirmed',activation_status='awaiting_email',submitted_at=?
                WHERE email=?''', (stamp, email))

        def interrupted_check(engine, accounts, stage, password, interval=0, activation_timeout=30):
            self.assertEqual(stage, 'activation')
            self.ledger.progress(email, activation='link_opened')
            engine.runtime_error = True

        with patch('app.Engine.check', autospec=True, side_effect=interrupted_check):
            self.ledger.enqueue_job(email, 'activation')
            self.service.jobs_wake.set()
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                job = self.ledger.db.execute("SELECT state,attempts,run_after FROM jobs WHERE kind='activation'").fetchone()
                if job['state'] == 'queued' and job['attempts'] == 1:
                    break
                time.sleep(.03)
        self.assertEqual(job['state'], 'queued')
        self.assertGreater(job['run_after'], time.time() + 20)
        self.assertEqual(self.ledger.get(email)['activation_status'], 'link_opened')
        self.assertEqual(self.ledger.queue_snapshot()['waiting'][0]['number'], 1)

    def test_activation_runtime_error_is_visible_and_retried(self):
        self.service.jobs_pause.set()
        self.request('/api/import', {'text': ROW})
        email = 'test@example.com'
        self.ledger.set(email, 'awaiting_email', submitted_at=now())
        self.ledger.progress(email, mail='usable', registration='confirmed',
                             activation='awaiting_email')
        self.ledger.enqueue_job(email, 'activation')
        job = self.ledger.pop_job()
        fake_engine = Mock(runtime_error=True)
        with patch('app.Engine', return_value=fake_engine):
            self.service.run_job(job, lambda: None)
        row = self.ledger.get(email)
        queued = self.ledger.db.execute('SELECT state,run_after FROM jobs WHERE id=?',
                                        (job['id'],)).fetchone()
        self.assertEqual((row['activation_status'], queued['state']),
                         ('awaiting_email', 'queued'))
        self.assertIn('检查中断', row['note'])
        self.assertGreater(queued['run_after'], time.time())

    def test_old_opened_activation_link_remains_in_retry_queue(self):
        self.request('/api/import', {'text':ROW})
        email = 'test@example.com'
        old = (datetime.now(timezone(timedelta(hours=8))) - timedelta(hours=1)).isoformat()
        with self.ledger.lock, self.ledger.db:
            self.ledger.db.execute('''UPDATE tasks SET status='awaiting_email',mail_status='usable',
                registration_status='confirmed',activation_status='link_opened',submitted_at=?
                WHERE email=?''', (old, email))
        with patch('app.Engine.check') as check:
            self.ledger.enqueue_job(email, 'activation')
            self.service.jobs_wake.set()
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                job = self.ledger.db.execute(
                    "SELECT state,attempts FROM jobs WHERE email=? AND kind='activation'", (email,)).fetchone()
                if job['state'] == 'queued' and job['attempts'] == 1:
                    break
                time.sleep(.03)
            check.assert_called_once()
        self.assertEqual(job['state'], 'queued')
        self.assertEqual(self.ledger.get(email)['activation_status'], 'link_opened')
        self.assertEqual(self.ledger.queue_snapshot()['waiting_count'], 1)

    def test_explicit_manual_activation_confirmation_updates_account(self):
        self.request('/api/import', {'text':ROW})
        email = 'test@example.com'
        stamp = datetime.now(timezone(timedelta(hours=8))).isoformat()
        with self.ledger.lock, self.ledger.db:
            self.ledger.db.execute('''UPDATE tasks SET status='awaiting_email',mail_status='usable',
                registration_status='confirmed',activation_status='awaiting_email',submitted_at=?
                WHERE email=?''', (stamp, email))
        payload = {'action':'confirm_activation','emails':[email]}
        self.assertEqual(self.request('/api/action', payload)[0], 400)
        payload['confirmed'] = True
        status, body, _ = self.request('/api/action', payload)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['count'], 1)
        row = self.ledger.get(email)
        self.assertEqual((row['status'], row['activation_status'], row['verified_by']),
                         ('success', 'activated', 'user'))

    def test_running_queue_shows_automatic_activation_step(self):
        self.request('/api/import', {'text':ROW})
        email = 'test@example.com'
        with self.ledger.lock, self.ledger.db:
            self.ledger.db.execute("INSERT INTO jobs(email,kind,state,run_after) VALUES(?,'activation','running',?)",
                                   (email, time.time()))
        self.service.background_engine = Mock(current=email, activity='激活链接已打开，正在验证激活结果。')
        try:
            queue = self.service.queue_snapshot()
            self.assertEqual(queue['running'][0]['number'], 1)
            self.assertIn('正在验证激活结果', queue['running'][0]['detail'])
        finally:
            self.service.background_engine = None

    def test_delivery_link_import_deduplicates_and_does_not_expose_link(self):
        url = 'https://mai.91kami.com/cpd/' + 'a' * 32 + '.aspx'
        account_text = '\n'.join((ROW, ROW, ROW.replace('test@example.com', 'other@example.com')))
        with patch('app.fetch_delivery_text', return_value=account_text) as fetch:
            status, body, _ = self.request('/api/import-link', {'url':url})
            self.assertEqual(status, 200)
            result = json.loads(body)
            self.assertEqual((result['loaded'], result['added'], result['duplicates']), (2, 2, 1))
            self.assertEqual(self.request('/api/import-link', {'url':url})[0], 200)
            self.assertEqual(len(self.ledger.rows()), 2)
            fetch.assert_called()
        for path in ('/api/state', '/api/export'):
            _, body, _ = self.request(path)
            self.assertNotIn(url, body)
            self.assertNotIn('PRIVATE_TOKEN', body)
        with patch('app.fetch_delivery_text', side_effect=ValueError('读取提货链接超时')):
            self.assertEqual(self.request('/api/import-link', {'url':url})[0], 400)
            self.assertFalse(self.service.importing)

    def test_delivery_link_pages_fetch_once_and_import_selected_pages(self):
        url = 'https://weiruan.yyccx.me/a1b2c3d4'
        text = '\n'.join(ROW.replace('test@example.com', f'user{i}@example.com')
                         for i in range(501))
        with patch('app.fetch_delivery_text', return_value=text) as fetch:
            status, body, _ = self.request('/api/import-link/prepare',
                                           {'url':url, 'page_size':500})
            self.assertEqual(status, 200)
            preview = json.loads(body)
            self.assertEqual((preview['total'], preview['pages'], preview['page_size']),
                             (501, 2, 500))
            self.assertEqual(len(self.ledger.rows()), 0)
            fetch.assert_called_once()
            token = preview['token']
            status, body, _ = self.request('/api/import-link/page', {'token':token, 'page':2})
            self.assertEqual(status, 200)
            self.assertEqual((json.loads(body)['loaded'], json.loads(body)['added']), (1, 1))
            self.assertEqual(len(self.ledger.rows()), 1)
            status, body, _ = self.request('/api/import-link/page', {'token':token, 'page':2})
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)['already_imported'])
            self.assertEqual(len(self.ledger.rows()), 1)
            status, body, _ = self.request('/api/import-link/page', {'token':token, 'page':1})
            self.assertEqual(status, 200)
            self.assertEqual((json.loads(body)['loaded'], json.loads(body)['added']), (500, 500))
            self.assertEqual(len(self.ledger.rows()), 501)
            fetch.assert_called_once()
            self.assertNotIn(url, self.request('/api/state')[1])
            self.assertEqual(self.request('/api/import-link/page', {'token':token, 'page':3})[0], 400)
            self.assertEqual(self.request('/api/import-link/prepare',
                                          {'url':url, 'page_size':0})[0], 400)
            self.service.link_sessions[token]['expires_at'] = time.monotonic() - 1
            self.assertEqual(self.request('/api/import-link/page', {'token':token, 'page':1})[0], 400)

    def test_open_saved_mailbox_uses_selected_account(self):
        self.request('/api/import', {'text':ROW})
        self.service.demo = False
        self.service.cdp_endpoint = 'http://127.0.0.1:1'
        with patch('app.BrowserRuntime') as browser_runtime:
            runtime = browser_runtime.return_value.__enter__.return_value
            runtime.attached = True
            runtime.context.pages = []
            status, body, _ = self.request('/api/open-mail', {'email':'test@example.com'})
            self.assertEqual(status, 200)
            runtime.task.assert_called_once()
            self.assertEqual(runtime.task.call_args.args[0].email, 'test@example.com')
            runtime.task.return_value.open_mailbox.assert_called_once()
            browser_runtime.assert_called_once_with(self.service.dashboard_url, self.service.cdp_endpoint,
                                                    require_attached=True)
            self.assertNotIn('PRIVATE_TOKEN', body)
        self.assertEqual(self.request('/api/open-mail', {'email':'missing@example.com'})[0], 400)

    def test_open_mail_starts_control_browser_when_server_used_no_open(self):
        self.request('/api/import', {'text':ROW})
        self.service.demo = False
        process, profile = Mock(), Mock()
        endpoint = 'http://127.0.0.1:12345'
        with patch('app.launch_control_browser', return_value=(process, profile, endpoint)) as launch:
            with patch('app.BrowserRuntime') as browser_runtime:
                runtime = browser_runtime.return_value.__enter__.return_value
                runtime.context.pages = []
                status, _, _ = self.request('/api/open-mail', {'email':'test@example.com'})
                self.assertEqual(status, 200)
                launch.assert_called_once_with(self.service.dashboard_url)
                browser_runtime.assert_called_once_with(self.service.dashboard_url, endpoint,
                                                        require_attached=True)
                runtime.task.return_value.open_mailbox.assert_called_once()
        self.assertEqual(self.service.cdp_endpoint, endpoint)

    def test_open_mail_reports_browser_start_failure_without_command_prompt(self):
        self.request('/api/import', {'text':ROW})
        self.service.demo = False
        with patch('app.launch_control_browser', return_value=(None, None, None)):
            status, body, _ = self.request('/api/open-mail', {'email':'test@example.com'})
        self.assertEqual(status, 400)
        self.assertIn('无法打开任务浏览器', body)
        self.assertNotIn('start.command', body)
        self.assertFalse(self.service.mail_opening)

    def test_failed_mailbox_open_keeps_mail_page_and_reports_stage(self):
        self.request('/api/import', {'text':ROW})
        self.service.demo = False
        self.service.cdp_endpoint = 'http://127.0.0.1:1'
        with patch('app.BrowserRuntime') as browser_runtime:
            runtime = browser_runtime.return_value.__enter__.return_value
            runtime.context.pages = []
            task = runtime.task.return_value
            task.open_mailbox.side_effect = TaskIssue('邮箱工具在“导入邮箱”步骤未完成，页面已保留供核对。')
            status, body, _ = self.request('/api/open-mail', {'email':'test@example.com'})
            self.assertEqual(status, 400)
            self.assertIn('页面已保留供核对', body)
            task.close.assert_not_called()
            self.assertIn('mail_error', self.request('/api/state')[1])
            self.assertNotIn('PRIVATE_TOKEN', body)

    def test_static_files_have_csp_no_injected_secret(self):
        status, html, headers = self.request('/', token=False)
        self.assertEqual(status, 200)
        self.assertNotIn(self.server.token, html)
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertEqual(self.request('/lifecycle.css', token=False)[0], 200)
        self.assertEqual(self.request('/../app.py')[0], 404)

    def test_full_demo_api_workflow(self):
        self.request('/api/import', {'text':ROW})
        status, _, _ = self.request('/api/start', {'authorized':True})
        self.assertEqual(status, 200)
        deadline = time.monotonic()+4
        while time.monotonic()<deadline:
            if self.ledger.get('test@example.com')['status']=='human':
                break
            time.sleep(.03)
        self.assertEqual(self.ledger.get('test@example.com')['status'], 'human')
        deadline = time.monotonic()+4
        while time.monotonic()<deadline and self.service.running():
            time.sleep(.03)
        self.assertEqual(self.ledger.get('test@example.com')['status'], 'human')
        self.assertEqual(self.ledger.get('test@example.com')['registration_status'], 'not_started')
        self.assertIsNone(self.ledger.get('test@example.com')['submitted_at'])
        status, body, _ = self.request('/api/resume-human', {'email':'test@example.com'})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)['queued'])
        deadline = time.monotonic()+4
        while time.monotonic()<deadline and self.service.engine.current != 'test@example.com':
            time.sleep(.03)
        self.assertEqual(self.service.engine.current, 'test@example.com')
        self.request('/api/action', {'action':'demo_continue'})
        self.service.worker.join(4)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and self.ledger.get('test@example.com')['status'] != 'success':
            time.sleep(.03)
        self.assertEqual(self.ledger.get('test@example.com')['status'], 'success')
        self.assertEqual(self.ledger.get('test@example.com')['activation_status'], 'activated')
        self.assertEqual(self.ledger.get('test@example.com')['followup_status'], 'todo')
        status, body, _ = self.request('/api/action', {'action':'set_followup','status':'done',
            'note':'人工完成','emails':['test@example.com']})
        self.assertEqual(status, 200)
        self.assertEqual(self.ledger.get('test@example.com')['followup_status'], 'done')
        self.assertEqual(self.request('/api/start', {'authorized':True})[0], 400)

    def test_two_browser_workers_take_one_queue_and_activation_waits_for_intake(self):
        emails = ['test@example.com', 'second@example.com', 'registered@example.com']
        text = '\n'.join(ROW.replace('test@example.com', email) for email in emails)
        self.assertEqual(self.request('/api/import', {'text':text})[0], 200)
        self.ledger.set(emails[2], 'awaiting_email', submitted_at=now())
        self.ledger.progress(emails[2], mail='usable', registration='confirmed', activation='awaiting_email')
        active = set()
        lock = threading.Lock()
        both_started = threading.Event()
        release = threading.Event()

        def hold_intake(engine, accounts, between_accounts=None):
            email = accounts[0].email
            engine.current = email
            engine.activity = '正在检查邮箱是否可用。'
            with lock:
                active.add(email)
                if len(active) == 2:
                    both_started.set()
            release.wait(3)
            engine.ledger.progress(email, mail='usable')
            engine.ledger.set(email, 'human', '邮箱可用，已进入成员领取池。')
            engine.current = None

        try:
            with patch('app.Engine.queue_usable_mailboxes', hold_intake):
                status, body, _ = self.request('/api/start',
                    {'authorized':True, 'emails':emails[:2]})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)['count'], 2)
                self.assertTrue(both_started.wait(3))
                queue = self.service.queue_snapshot()
                self.assertEqual({item['email'] for item in queue['running'] if item['kind'] == 'intake'},
                                 set(emails[:2]))
                self.ledger.enqueue_job(emails[2], 'activation')
                self.service.jobs_wake.set()
                self.assertEqual(self.ledger.db.execute(
                    "SELECT state FROM jobs WHERE email=? AND kind='activation'", (emails[2],)).fetchone()[0],
                    'queued')
                self.assertTrue(self.service.running())
        finally:
            release.set()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and self.service.running():
            time.sleep(.02)
        self.assertFalse(self.service.running())
        self.assertEqual({row['status'] for row in self.ledger.rows() if row['email'] in emails[:2]},
                         {'human'})
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and self.ledger.get(emails[2])['status'] != 'success':
            time.sleep(.02)
        self.assertEqual(self.ledger.get(emails[2])['status'], 'success')

    def test_site_limit_defers_remaining_intake_instead_of_dropping_queue(self):
        emails = ['test@example.com', 'second@example.com', 'third@example.com']
        self.assertEqual(self.request('/api/import', {'text':'\n'.join(
            ROW.replace('test@example.com', email) for email in emails)})[0], 200)
        other_started = threading.Event()
        release = threading.Event()

        def limited_intake(engine, accounts, between_accounts=None):
            email = accounts[0].email
            engine.current = email
            if email == emails[0]:
                other_started.wait(3)
                engine.ledger.progress(email, mail='error')
                engine.ledger.set(email, 'failed', '网站拒绝访问或限制请求。')
                engine.batch_halted = True
                engine.runtime_error = True
            else:
                other_started.set()
                release.wait(3)
                engine.ledger.progress(email, mail='usable')
                engine.ledger.set(email, 'human')
            engine.current = None

        try:
            with patch('app.Engine.queue_usable_mailboxes', limited_intake):
                self.assertEqual(self.request('/api/start', {'authorized':True})[0], 200)
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    waiting = self.ledger.db.execute("""SELECT COUNT(*) FROM jobs
                        WHERE kind='intake' AND state='queued' AND run_after>?""",
                        (time.time() + 2,)).fetchone()[0]
                    if waiting >= 2:
                        break
                    time.sleep(.02)
                self.assertGreaterEqual(waiting, 2)
                self.assertTrue(self.service.running())
                self.assertEqual(self.service.queue_snapshot()['waiting'][0]['kind'], 'intake')
                self.assertLessEqual(self.ledger.next_intake_run_after() - time.time(), 5)
        finally:
            release.set()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if not any(item['kind'] == 'intake' for item in self.service.queue_snapshot()['running']):
                break
            time.sleep(.02)
        self.assertIn('秒后恢复入池', self.service.snapshot()['current_activity'])

    def test_two_operators_receive_distinct_human_links(self):
        second = ROW.replace('test@example.com','second@example.com')
        self.request('/api/import', {'text':ROW + '\n' + second})
        for email in ('test@example.com','second@example.com'):
            self.ledger.set(email, 'human', '待人机验证')
            self.ledger.progress(email, mail='usable')
        self.assertEqual(self.request('/api/operators', {'name':'alice','password':'long-test-password-one'})[0], 200)
        self.assertEqual(self.request('/api/operators', {'name':'bob','password':'long-test-password-two'})[0], 200)
        cookies = {}
        for name, password in (('alice','long-test-password-one'),('bob','long-test-password-two')):
            status, _, headers = self.request('/api/human/login', {'name':name,'password':password}, token=False)
            self.assertEqual(status, 200)
            cookies[name] = headers['Set-Cookie'].split(';',1)[0]
        self.assertEqual(self.request('/api/human/list', token=False)[0], 401)
        status, body, _ = self.request('/api/human/list', token=False,
                                       headers={'Cookie':cookies['alice']})
        self.assertEqual(status, 200)
        self.assertEqual({item['email'] for item in json.loads(body)['items']},
                         {'test@example.com', 'second@example.com'})
        claims = {}
        for name, email in (('alice','second@example.com'),('bob','test@example.com')):
            headers = {'Cookie':cookies[name]}
            status, body, _ = self.request('/api/human/claim', {'email':email}, token=False, headers=headers)
            self.assertEqual(status, 200)
            claims[name] = json.loads(body)['claim']
            self.assertEqual(claims[name]['email'], email)
            self.assertEqual(self.request('/api/human/claim', {'email':email}, token=False, headers=headers)[0], 200)
        self.assertNotEqual(claims['alice']['email'], claims['bob']['email'])
        self.assertEqual(self.request('/api/human/input',
            {'claim_id':claims['alice']['claim_id'],'command':{'type':'click','x':1,'y':1}},
            token=False, headers={'Cookie':cookies['bob']})[0], 400)
        deadline = time.monotonic()+2
        while time.monotonic()<deadline and self.service.human_sessions.get(claims['alice']['claim_id']).state!='ready':
            time.sleep(.01)
        for kind in ('down', 'move', 'up'):
            self.assertEqual(self.request('/api/human/input',
                {'claim_id':claims['alice']['claim_id'],'command':{'type':kind,'x':10,'y':10}},
                token=False, headers={'Cookie':cookies['alice']})[0], 200)
        status, _, _ = self.request('/api/human/demo-complete',
            {'claim_id':claims['alice']['claim_id']}, token=False, headers={'Cookie':cookies['alice']})
        self.assertEqual(status, 200)
        deadline = time.monotonic()+4
        while time.monotonic()<deadline and self.ledger.get(claims['alice']['email'])['status']!='success':
            time.sleep(.03)
        self.assertEqual(self.ledger.get(claims['alice']['email'])['status'], 'success')
        self.assertEqual(self.ledger.get(claims['bob']['email'])['status'], 'authenticating')
        self.assertEqual(self.request('/api/state', token=False, headers={'Cookie':cookies['alice']})[0], 200)

    def test_human_link_starts_after_pool_assignment(self):
        second = ROW.replace('test@example.com', 'second@example.com')
        self.request('/api/import', {'text':ROW + '\n' + second})
        self.assertEqual(self.request('/api/start', {'authorized':True})[0], 200)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if self.ledger.get('test@example.com')['status'] == 'human':
                break
            time.sleep(.02)
        status, body, _ = self.request('/api/resume-human', {'email':'test@example.com'})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)['queued'])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.service.operation == 'human' and self.service.engine.current == 'test@example.com':
                break
            time.sleep(.02)
        self.assertEqual(self.service.operation, 'human')
        self.assertEqual(self.request('/api/action', {'action':'demo_continue'})[0], 200)
        self.service.worker.join(5)
        self.assertFalse(self.service.running())
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and self.ledger.get('test@example.com')['status'] != 'success':
            time.sleep(.03)
        self.assertEqual(self.ledger.get('test@example.com')['status'], 'success')
        self.assertEqual(self.ledger.get('second@example.com')['status'], 'human')


if __name__ == '__main__':
    unittest.main()
