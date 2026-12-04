import http.client
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

from app import HumanAPIHandler, Server, Service, local_origin
from automation import TaskIssue
from core import Ledger, parse_accounts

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
            self.service.engine.control.stop.set()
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
        data, status, result_headers = response.read().decode(), response.status, dict(response.getheaders())
        connection.close()
        return status, data, result_headers

    def test_session_required_and_origin_host_checks(self):
        self.assertEqual(self.request('/api/state', token=False)[0], 403)
        self.assertEqual(self.request('/api/state', headers={'Origin':'https://evil.test'})[0], 403)
        self.assertEqual(self.request('/api/state', headers={'Host':'evil.test'})[0], 403)
        self.assertEqual(self.request('/api/state')[0], 200)

    def test_public_listener_exposes_only_manual_operator_api(self):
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
            self.assertEqual(request('/api/state')[0], 404)
            self.assertEqual(request('/api/import', {'text':ROW})[0], 404)
            self.assertEqual(request('/api/human/demo-complete', {})[0], 404)
            self.assertEqual(request('/api/human/list')[0], 404)
            self.assertEqual(request('/api/human/input', {})[0], 404)
            self.assertEqual(request('/api/human/manual/current')[0], 401)
            self.assertEqual(request('/api/human/manual/current', host='evil.test')[0], 403)
            status, _, headers = request('/api/human/login',
                                         {'name':'helper', 'password':'long-test-password'})
            self.assertEqual(status, 200)
            self.assertIn('Secure', headers['Set-Cookie'])
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            self.assertEqual(request('/api/human/manual/current', cookie=cookie)[0], 200)
            self.assertEqual(request('/api/human/list', cookie=cookie)[0], 404)
            self.assertEqual(self.request('/api/import', {'text':ROW})[0], 200)
            self.ledger.set('test@example.com', 'human', '待人机验证')
            status, body, _ = request('/api/human/manual/claim', {}, cookie=cookie)
            self.assertEqual(status, 200)
            self.assertNotIn('PRIVATE_MAIL_PASSWORD', body)
            self.assertNotIn('PRIVATE_TOKEN', body)
            claim = json.loads(body)['claim']
            self.assertEqual(claim['password'], 'Chilam0827')
            self.assertEqual(request('/api/human/claim', {}, cookie=cookie)[0], 404)
            status, body, _ = request('/api/human/manual/next',
                                      {'claim_id':claim['claim_id']}, cookie=cookie)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['completed_email'], 'test@example.com')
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

    def test_start_requires_explicit_ack_and_valid_settings(self):
        self.request('/api/import', {'text':ROW})
        self.assertEqual(self.request('/api/start', {})[0], 400)
        self.assertEqual(self.request('/api/start', {'authorized':True,'interval':0})[0], 400)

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
            ('activation', 'activation_status', 'review'),
            ('login', 'login_status', 'success'),
        ):
            status, _, _ = self.request('/api/check', {'stage':stage,'emails':['test@example.com']})
            self.assertEqual(status, 200)
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and self.ledger.get('test@example.com')[column] != expected:
                time.sleep(.03)
            self.assertEqual(self.ledger.get('test@example.com')[column], expected)
        row = self.ledger.get('test@example.com')
        self.assertIsNone(row['submitted_at'])
        self.assertEqual(row['status'], 'queued')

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
        self.service.worker.join(4)
        self.assertEqual(self.ledger.get('test@example.com')['status'], 'human')
        status, body, _ = self.request('/api/resume-human', {'email':'test@example.com'})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)['queued'])
        deadline = time.monotonic()+4
        while time.monotonic()<deadline and self.service.engine.current != 'test@example.com':
            time.sleep(.03)
        self.assertEqual(self.service.engine.current, 'test@example.com')
        self.request('/api/action', {'action':'demo_continue'})
        self.service.worker.join(4)
        self.assertEqual(self.ledger.get('test@example.com')['status'], 'success')
        self.assertEqual(self.ledger.get('test@example.com')['activation_status'], 'activated')
        self.assertEqual(self.ledger.get('test@example.com')['followup_status'], 'todo')
        status, body, _ = self.request('/api/action', {'action':'set_followup','status':'done',
            'note':'人工完成','emails':['test@example.com']})
        self.assertEqual(status, 200)
        self.assertEqual(self.ledger.get('test@example.com')['followup_status'], 'done')
        self.assertEqual(self.request('/api/start', {'authorized':True})[0], 400)

    def test_two_operators_receive_distinct_human_links(self):
        second = ROW.replace('test@example.com','second@example.com')
        self.request('/api/import', {'text':ROW + '\n' + second})
        for email in ('test@example.com','second@example.com'):
            self.ledger.set(email, 'human', '待人机验证')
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
        self.assertEqual(self.request('/api/state', token=False, headers={'Cookie':cookies['alice']})[0], 403)

    def test_human_link_queues_behind_active_account(self):
        second = ROW.replace('test@example.com', 'second@example.com')
        self.request('/api/import', {'text':ROW + '\n' + second})
        self.assertEqual(self.request('/api/start', {'authorized':True})[0], 200)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if self.ledger.get('test@example.com')['status'] == 'human' and self.service.running():
                break
            time.sleep(.02)
        self.assertTrue(self.service.running())
        status, body, _ = self.request('/api/resume-human', {'email':'test@example.com'})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)['queued'])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.service.operation == 'human' and self.service.engine.current == 'test@example.com':
                break
            time.sleep(.02)
        self.assertEqual(self.service.operation, 'human')
        self.assertEqual(self.request('/api/action', {'action':'demo_continue'})[0], 200)
        self.service.worker.join(5)
        self.assertFalse(self.service.running())
        self.assertEqual(self.ledger.get('test@example.com')['status'], 'success')
        self.assertEqual(self.ledger.get('second@example.com')['status'], 'human')


if __name__ == '__main__':
    unittest.main()
