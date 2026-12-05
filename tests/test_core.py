import tempfile
import unittest
import sqlite3
import stat
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from core import (ACT_LABELS, LOGIN_LABELS, REG_LABELS, Ledger, TZ, csv_cell,
                  links_in, new_link, now, parse_accounts, valid_link, valid_password)
from link_import import delivery_page_url, fetch_delivery_text, valid_delivery_link


ROW = 'person@example.com----MAIL_SECRET----00000000-0000-0000-0000-000000000001----TOKEN_SECRET'


class CoreTests(unittest.TestCase):
    def test_operator_can_use_any_nonempty_password(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            ledger.add_operator('op', '1')
            self.assertIsNotNone(ledger.login_operator('op', '1'))
            with self.assertRaises(ValueError):
                ledger.add_operator('op', '')
            self.assertIsNotNone(ledger.login_operator('op', '1'))
            ledger.close()

    def test_manual_claim_completion_is_owned_atomic_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'tasks.db'
            ledger = Ledger(path)
            accounts, _ = parse_accounts('\n'.join((ROW, ROW.replace('person@example.com','other@example.com'))))
            ledger.import_accounts(accounts)
            for account in accounts:
                ledger.set(account.email, 'human', '待人机验证')
            first = ledger.claim_next_human('alice', mode='manual')
            second = ledger.claim_next_human('bob', mode='manual')
            self.assertNotEqual(first['email'], second['email'])
            self.assertIsNone(ledger.human_claim('alice'))
            with self.assertRaises(ValueError):
                ledger.claim_next_human('alice', mode='browser')
            with self.assertRaises(ValueError):
                ledger.complete_manual_human('bob', first['claim_id'])
            completed = ledger.complete_manual_human('alice', first['claim_id'])
            self.assertFalse(completed['already_completed'])
            self.assertEqual(ledger.get(first['email'])['status'], 'awaiting_email')
            self.assertEqual(ledger.get(first['email'])['registration_status'], 'confirmed')
            self.assertEqual(ledger.job_counts().get('queued'), 1)
            self.assertEqual(ledger.db.execute(
                "SELECT priority FROM jobs WHERE email=? AND kind='activation'",
                (first['email'],)).fetchone()[0], 3)
            self.assertTrue(ledger.complete_manual_human('alice', first['claim_id'])['already_completed'])
            self.assertEqual(ledger.job_counts().get('queued'), 1)
            ledger.close()
            ledger = Ledger(path)
            self.assertEqual(ledger.human_claim('bob', mode='manual')['claim_id'], second['claim_id'])
            self.assertEqual(ledger.get(second['email'])['status'], 'authenticating')
            self.assertTrue(ledger.complete_manual_human('alice', first['claim_id'])['already_completed'])
            ledger.close()

    def test_manual_activation_confirmation_finishes_pending_check(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            account = parse_accounts(ROW)[0][0]
            ledger.import_accounts([account])
            ledger.set(account.email, 'human')
            claim = ledger.claim_next_human('alice', mode='manual')
            ledger.complete_manual_human('alice', claim['claim_id'])
            self.assertEqual(ledger.confirm_manual_activation([account.email]), 1)
            row = ledger.get(account.email)
            self.assertEqual((row['status'], row['activation_status'], row['verified_by'],
                              row['followup_status']), ('success', 'activated', 'user', 'todo'))
            self.assertEqual([job['kind'] for job in ledger.queue_snapshot()['waiting']], ['login'])
            self.assertEqual(ledger.confirm_manual_activation([account.email]), 0)
            ledger.close()

    def test_old_activation_age_review_resumes_on_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'tasks.db'
            ledger = Ledger(path)
            account = parse_accounts(ROW)[0][0]
            ledger.import_accounts([account])
            ledger.set(account.email, 'human')
            claim = ledger.claim_next_human('alice', mode='manual')
            ledger.complete_manual_human('alice', claim['claim_id'])
            original = ledger.get(account.email)['submitted_at']
            with ledger.db:
                ledger.db.execute("""UPDATE tasks SET status='review',activation_status='review',
                    note='等待激活邮件超时；保留注册提交记录，请核对邮件或 TVB 页面。'
                    WHERE email=?""", (account.email,))
                ledger.db.execute("UPDATE jobs SET state='review' WHERE email=?", (account.email,))
            ledger.close()
            ledger = Ledger(path)
            resumed = ledger.get(account.email)
            self.assertEqual((resumed['status'], resumed['registration_status'],
                              resumed['activation_status'], resumed['submitted_at']),
                             ('awaiting_email', 'confirmed', 'awaiting_email', original))
            self.assertEqual(ledger.job_counts().get('queued'), 1)
            self.assertEqual(ledger.human_candidates(), [])
            self.assertEqual(ledger.confirm_manual_activation([account.email]), 1)
            row = ledger.get(account.email)
            self.assertEqual((row['status'], row['registration_status'], row['activation_status'],
                              row['submitted_at']), ('success', 'confirmed', 'activated', original))
            ledger.close()

    def test_manual_activation_accepts_opened_link_and_syncs_all_statuses(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            account = parse_accounts(ROW)[0][0]
            ledger.import_accounts([account])
            ledger.set(account.email, 'review', submitted_at=now())
            ledger.progress(account.email, mail='usable', registration='existing',
                            activation='link_opened', login='review')
            ledger.enqueue_job(account.email, 'activation')
            self.assertEqual(ledger.confirm_manual_activation([account.email]), 1)
            row = ledger.get(account.email)
            self.assertEqual((row['status'], row['registration_status'], row['activation_status'],
                              row['followup_status'], row['login_status'], row['verified_by']),
                             ('success', 'confirmed', 'activated', 'todo', 'review', 'user'))
            self.assertEqual([job['kind'] for job in ledger.queue_snapshot()['waiting']], ['login'])
            ledger.close()

    def test_confirmed_activation_repairs_overall_status_without_changing_source(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            account = parse_accounts(ROW)[0][0]
            ledger.import_accounts([account])
            ledger.set(account.email, 'review', verified_by='browser')
            ledger.progress(account.email, activation='activated')
            ledger.ensure_activated_status(account.email)
            row = ledger.get(account.email)
            self.assertEqual((row['status'], row['registration_status'], row['followup_status'],
                              row['verified_by']), ('success', 'confirmed', 'todo', 'browser'))
            ledger.close()

    def test_operator_claims_are_unique_expire_and_submit_once(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            accounts, _ = parse_accounts('\n'.join((ROW, ROW.replace('person@example.com','other@example.com'))))
            ledger.import_accounts(accounts)
            for account in accounts:
                ledger.set(account.email, 'human', '待人机验证')
            ledger.add_operator('alice', 'long-test-password-one')
            token = ledger.login_operator('alice', 'long-test-password-one')
            self.assertEqual(ledger.operator_for_token(token), 'alice')
            self.assertEqual(len(ledger.human_candidates()), 2)
            first = ledger.claim_next_human('alice', 'other@example.com')
            self.assertEqual(first['email'], 'other@example.com')
            self.assertEqual(ledger.claim_next_human('alice', 'other@example.com')['claim_id'], first['claim_id'])
            with self.assertRaises(ValueError):
                ledger.claim_next_human('alice', 'person@example.com')
            second = ledger.claim_next_human('bob', 'person@example.com')
            self.assertNotEqual(first['email'], second['email'])
            self.assertEqual(ledger.human_candidates(), [])
            self.assertEqual(ledger.get(first['email'])['status'], 'authenticating')
            with self.assertRaises(ValueError):
                ledger.claim_human_submission('bob', first['claim_id'])
            ledger.claim_human_submission('alice', first['claim_id'])
            with self.assertRaises(ValueError):
                ledger.claim_human_submission('alice', first['claim_id'])
            ledger.complete_human_registration('alice', first['claim_id'])
            self.assertEqual(ledger.get(first['email'])['status'], 'awaiting_email')
            self.assertEqual(ledger.job_counts().get('queued'), 1)
            self.assertEqual(ledger.db.execute(
                "SELECT priority FROM jobs WHERE email=? AND kind='activation'",
                (first['email'],)).fetchone()[0], 3)
            ledger.db.execute('UPDATE human_claims SET deadline=0 WHERE claim_id=?', (second['claim_id'],))
            self.assertEqual(ledger.expire_claims(), [second['claim_id']])
            self.assertEqual(ledger.get(second['email'])['status'], 'human')
            ledger.logout_operator(token)
            self.assertIsNone(ledger.operator_for_token(token))
            ledger.close()

    def test_restart_releases_interrupted_claim_and_reviews_running_job(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'tasks.db'
            ledger=Ledger(path)
            account=parse_accounts(ROW)[0][0]
            ledger.import_accounts([account])
            ledger.set(account.email,'human','待认证')
            claim=ledger.claim_next_human('alice')
            ledger.enqueue_job(account.email,'mail')
            self.assertIsNotNone(ledger.pop_job())
            ledger.close()
            ledger=Ledger(path)
            self.assertEqual(ledger.get(account.email)['status'],'human')
            self.assertIsNone(ledger.human_claim('alice',claim['claim_id']))
            self.assertEqual(ledger.job_counts().get('review'),1)
            ledger.close()

    def test_restart_clears_interrupted_login_checking_label(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'tasks.db'
            ledger = Ledger(path)
            account = parse_accounts(ROW)[0][0]
            ledger.add([account])
            ledger.progress(account.email, login='checking')
            ledger.close()
            ledger = Ledger(path)
            self.assertEqual(ledger.get(account.email)['login_status'], 'review')
            self.assertIn('登录检查中断', ledger.get(account.email)['note'])
            ledger.close()

    def test_displayed_stage_labels_are_three_clear_states(self):
        self.assertEqual(set(REG_LABELS.values()), {'未检查', '未注册', '已注册'})
        self.assertEqual(set(ACT_LABELS.values()), {'无邮件', '待点击', '已激活'})
        self.assertEqual(set(LOGIN_LABELS.values()), {'未检查', '待检查', '登录正常'})
        self.assertEqual(REG_LABELS['submitted'], '未检查')

    def test_delivery_link_allowlist(self):
        good = 'https://mai.91kami.com/tq/#/cpd/detail?token=' + 'a' * 32
        direct = 'https://mai.91kami.com/cpd/' + 'a' * 32 + '.aspx'
        weiruan = 'https://weiruan.yyccx.me/a1b2c3d4'
        self.assertTrue(valid_delivery_link(good))
        self.assertTrue(valid_delivery_link(direct))
        self.assertTrue(valid_delivery_link(weiruan))
        self.assertEqual(delivery_page_url(weiruan), weiruan)
        self.assertEqual(delivery_page_url(direct), good.replace('/tq/#', '/tq/index.html#'))
        self.assertTrue(valid_delivery_link(good.replace('/tq/#', '/tq/index.html#')))
        for bad in (good.replace('https:', 'http:'), good.replace('mai.91kami.com', 'mai.91kami.com.evil.test'),
                    good.replace('/cpd/detail', '/cpd/other'), good + '&next=evil',
                    good.replace('token=', 'other='), direct + '?next=evil',
                    direct.replace('mai.91kami.com', 'mai.91kami.com.evil.test'),
                    weiruan.replace('https:', 'http:'), weiruan + '?next=evil',
                    weiruan + '#data', weiruan + 'extra',
                    weiruan.replace('weiruan.yyccx.me', 'weiruan.yyccx.me.evil.test')):
            self.assertFalse(valid_delivery_link(bad))

    def test_weiruan_link_reads_embedded_rows_without_running_script(self):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def read(self, *_):
                rows = [ROW, ROW.replace('person@example.com', 'other@example.com')]
                return ('<html><script>var DATA = ' + json.dumps(rows)
                        + '; throw new Error("not executed");</script></html>').encode()
        url = 'https://weiruan.yyccx.me/a1b2c3d4'
        with patch('link_import.urlopen', return_value=Response()) as open_url:
            self.assertEqual(fetch_delivery_text(url).splitlines(),
                             [ROW, ROW.replace('person@example.com', 'other@example.com')])
            self.assertEqual(open_url.call_args.args[0].full_url, url)

    def test_weiruan_link_rejects_invalid_embedded_data_without_leaking_it(self):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def read(self, *_):
                return b'<script>var DATA = {"error":"PRIVATE_TOKEN"};</script>'
        with patch('link_import.urlopen', return_value=Response()):
            with self.assertRaisesRegex(ValueError, '无法读取') as raised:
                fetch_delivery_text('https://weiruan.yyccx.me/a1b2c3d4')
            self.assertNotIn('PRIVATE_TOKEN', str(raised.exception))

    def test_delivery_link_reads_account_rows_without_browser(self):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def read(self, *_):
                return json.dumps({'IsSuccess': True, 'Data': json.dumps([
                    {'CardPwdArr': [{'c': ROW}, {'c': ROW.replace('person@example.com', 'other@example.com')}]}
                ])}).encode()
        url = 'https://mai.91kami.com/cpd/' + 'a' * 32 + '.aspx'
        with patch('link_import.urlopen', return_value=Response()) as open_url:
            self.assertEqual(fetch_delivery_text(url).splitlines(),
                             [ROW, ROW.replace('person@example.com', 'other@example.com')])
            request = open_url.call_args.args[0]
            self.assertEqual(request.full_url, 'https://mai.91kami.com/api/Cpd/Detail')
            self.assertEqual(json.loads(request.data)['token'], 'a' * 32)

    def test_delivery_link_rejects_invalid_response_without_leaking_data(self):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def read(self, *_):
                return b'{"IsSuccess":false,"Error_Msg":"PRIVATE_TOKEN"}'
        url = 'https://mai.91kami.com/cpd/' + 'a' * 32 + '.aspx'
        with patch('link_import.urlopen', return_value=Response()):
            with self.assertRaisesRegex(ValueError, '无法读取') as raised:
                fetch_delivery_text(url)
            self.assertNotIn('PRIVATE_TOKEN', str(raised.exception))

    def test_credentials_persist_update_and_clear_without_resetting_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'tasks.db'
            ledger = Ledger(path)
            accounts, _ = parse_accounts(ROW)
            self.assertEqual(ledger.import_accounts(accounts), 1)
            ledger.set(accounts[0].email, 'failed', '稍后重试')
            ledger.close()
            ledger = Ledger(path)
            self.assertEqual(ledger.load_accounts()[0].import_line(), ROW)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            updated, _ = parse_accounts(ROW.replace('MAIL_SECRET', 'NEW_MAIL_SECRET'))
            self.assertEqual(ledger.import_accounts(updated), 0)
            self.assertEqual(len(ledger.load_accounts()), 1)
            self.assertEqual(ledger.get(accounts[0].email)['status'], 'failed')
            self.assertEqual(ledger.load_accounts()[0].password, 'NEW_MAIL_SECRET')
            self.assertNotIn('NEW_MAIL_SECRET', ledger.export_csv())
            ledger.clear_accounts()
            self.assertEqual(ledger.load_accounts(), [])
            self.assertEqual(ledger.get(accounts[0].email)['status'], 'failed')
            ledger.close()
            self.assertNotIn(b'NEW_MAIL_SECRET', path.read_bytes())

    def test_activation_without_login_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'tasks.db'
            ledger = Ledger(path)
            accounts, _ = parse_accounts(ROW)
            ledger.add(accounts)
            ledger.progress(accounts[0].email, activation='activated')
            ledger.set(accounts[0].email, 'success', '激活完成', verified_by='browser')
            ledger.close()
            ledger = Ledger(path)
            row = ledger.get(accounts[0].email)
            self.assertEqual(row['activation_status'], 'activated')
            self.assertEqual(row['login_status'], 'unknown')
            ledger.close()

    def test_import_dedup_and_tabs_without_secrets_in_repr(self):
        accounts, duplicates = parse_accounts('\ufeff# comment\n' + ROW + '\n' + ROW.replace('----', '\t'))
        self.assertEqual((len(accounts), duplicates), (1, 1))
        self.assertNotIn('MAIL_SECRET', repr(accounts))
        self.assertEqual(accounts[0].import_line(), ROW)

    def test_parser_errors_do_not_echo_secrets(self):
        for text in [ROW.replace('----', ' ', 1), ROW.replace('00000000-0000-0000-0000-000000000001', 'MY_SECRET')]:
            with self.assertRaises(ValueError) as caught:
                parse_accounts(text)
            self.assertNotIn('SECRET', str(caught.exception))

    def test_password_validation(self):
        self.assertTrue(valid_password('Example123'))
        for bad in [None, 'lower123', 'ALLUPPER123', 'NoNumbers', 'Aa12345', 'A1a' * 100]:
            self.assertFalse(valid_password(bad))

    def test_activation_origin_and_path_restricted(self):
        self.assertTrue(valid_link('https://id.tvb.com/tc/email/verify/a-B_23'))
        for link in ['http://id.tvb.com/tc/email/verify/x',
                     'https://id.tvb.com.evil.test/tc/email/verify/x',
                     'https://id.tvb.com@evil.test/tc/email/verify/x',
                     'https://id.tvb.com:443/tc/email/verify/x',
                     'https://id.tvb.com/tc/email/verify/%2e%2e',
                     'https://id.tvb.com/tc/email/verify/x?next=evil',
                     'https://id.tvb.com/tc/email/verify/x#fragment',
                     'https://id.tvb.com/logout']:
            self.assertFalse(valid_link(link), link)

    def test_new_link_uses_latest_mail_without_submission_date_cutoff(self):
        current = datetime.now(TZ)
        link = 'https://id.tvb.com/tc/email/verify/abc'
        msg = {'subject':'TVB 會員賬戶確認電郵','date':current.strftime('%Y/%m/%d %H:%M'),'preview':link}
        self.assertEqual(new_link([msg], set()), link)
        self.assertIsNone(new_link([msg], {link}))
        self.assertIsNone(new_link([dict(msg, subject='Other')], set()))
        old_message = dict(msg, date=(current-timedelta(days=1)).strftime('%Y/%m/%d %H:%M'))
        self.assertEqual(new_link([old_message], set()), link)
        newer = dict(msg, preview='https://id.tvb.com/tc/email/verify/newer')
        self.assertEqual(new_link([old_message, newer], set()), newer['preview'])
        self.assertEqual(new_link([dict(msg, date=''), old_message], set()), link)
        self.assertEqual(new_link([msg, newer], set()), link)
        with self.assertRaises(ValueError):
            new_link([dict(msg,preview=link + ' https://id.tvb.com/tc/email/verify/another')], set())

    def test_duplicate_submission_guard_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'tasks.db'
            ledger = Ledger(path)
            accounts, _ = parse_accounts(ROW)
            ledger.add(accounts)
            ledger.set(accounts[0].email, 'filling')
            stamp = ledger.claim_submission(accounts[0].email)
            with self.assertRaises(ValueError):
                ledger.claim_submission(accounts[0].email)
            ledger.close()
            ledger = Ledger(path)
            row = ledger.get(accounts[0].email)
            self.assertEqual(row['status'], 'review')
            self.assertEqual(row['submitted_at'], stamp)
            self.assertNotIn('MAIL_SECRET', ledger.export_csv())
            self.assertNotIn('TOKEN_SECRET', ledger.export_csv())
            ledger.close()
            self.assertNotIn(b'MAIL_SECRET', path.read_bytes())
            self.assertNotIn(b'TOKEN_SECRET', path.read_bytes())

    def test_pending_human_task_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'tasks.db'
            ledger = Ledger(path)
            accounts, _ = parse_accounts(ROW)
            ledger.add(accounts)
            ledger.set(accounts[0].email, 'human')
            ledger.close()
            ledger = Ledger(path)
            self.assertEqual(ledger.get(accounts[0].email)['status'], 'human')
            ledger.close()

    def test_csv_formula_defense(self):
        self.assertEqual(csv_cell('=SUM(1,1)'), "'=SUM(1,1)")
        self.assertEqual(csv_cell('+person@example.com'), "'+person@example.com")
        self.assertEqual(csv_cell('person@example.com'), 'person@example.com')

    def test_bulk_10000_import_and_limit(self):
        rows = '\n'.join(ROW.replace('person@', f'person{i}@') for i in range(10000))
        accounts, duplicates = parse_accounts(rows)
        self.assertEqual((len(accounts), duplicates), (10000, 0))
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            self.assertEqual(ledger.add(accounts), 10000)
            self.assertEqual(ledger.add(accounts), 0)
            self.assertEqual(len(ledger.rows()), 10000)
            self.assertEqual((ledger.rows()[0]['number'], ledger.rows()[-1]['number']), (1, 10000))
            ledger.close()
        with self.assertRaises(ValueError):
            parse_accounts(rows+'\n'+ROW)

    def test_live_queue_numbers_claims_and_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            accounts, _ = parse_accounts('\n'.join(
                ROW.replace('person@', f'person{i}@') for i in range(3)))
            ledger.import_accounts(accounts)
            ledger.set(accounts[0].email, 'human')
            ledger.set(accounts[1].email, 'human')
            claim = ledger.claim_next_human('alice', accounts[1].email, mode='manual')
            ledger.enqueue_job(accounts[2].email, 'mail')
            queue = ledger.queue_snapshot()
            self.assertEqual(queue['running_count'], 1)
            self.assertEqual(queue['running'][0]['number'], 2)
            self.assertEqual(queue['waiting_count'], 1)
            self.assertEqual({item['number'] for item in queue['waiting']}, {3})
            self.assertIsInstance(queue['waiting'][0]['run_after'], float)
            self.assertEqual(ledger.get(claim['email'])['number'], 2)
            ledger.close()

    def test_background_checks_prioritize_registration_before_activation_and_login(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            accounts, _ = parse_accounts('\n'.join(
                ROW.replace('person@', f'person{i}@') for i in range(4)))
            ledger.import_accounts(accounts)
            for account, kind in zip(accounts, ('login', 'activation', 'registration', 'mail')):
                ledger.enqueue_job(account.email, kind)
            self.assertEqual([item['kind'] for item in ledger.queue_snapshot()['waiting']],
                             ['mail', 'registration', 'login', 'activation'])
            self.assertEqual([ledger.pop_job()['kind'] for _ in accounts],
                             ['mail', 'registration', 'login', 'activation'])
            ledger.close()

    def test_new_activation_does_not_jump_ahead_of_older_due_activation(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            accounts, _ = parse_accounts('\n'.join(
                ROW.replace('person@', f'person{i}@') for i in range(2)))
            ledger.import_accounts(accounts)
            ledger.enqueue_job(accounts[0].email, 'activation')
            ledger.db.execute("UPDATE jobs SET run_after=run_after-60 WHERE email=?",
                              (accounts[0].email,))
            ledger.set(accounts[1].email, 'human')
            claim = ledger.claim_next_human('alice', mode='manual')
            ledger.complete_manual_human('alice', claim['claim_id'])
            self.assertEqual(ledger.pop_job()['email'], accounts[0].email)
            ledger.close()

    def test_rebuild_activation_queue_orders_existing_before_new_completions(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            accounts, _ = parse_accounts('\n'.join(
                ROW.replace('person@', f'person{i}@') for i in range(5)))
            ledger.import_accounts(accounts)
            with ledger.db:
                for index, account in enumerate(accounts[:4]):
                    ledger.db.execute('''UPDATE tasks SET mail_status='usable',
                        registration_status=?,activation_status=?,status=? WHERE email=?''',
                        ('existing' if index == 3 else 'confirmed',
                         'activated' if index == 2 else 'review',
                         'success' if index == 2 else 'review', account.email))
            self.assertEqual(ledger.rebuild_activation_queue(), {'activation': 3, 'login': 1})
            waiting = ledger.queue_snapshot()['waiting']
            self.assertEqual([item['number'] for item in waiting], [1, 3, 2, 4])
            self.assertEqual([item['kind'] for item in waiting],
                             ['activation', 'login', 'activation', 'activation'])
            ledger.set(accounts[4].email, 'human')
            claim = ledger.claim_next_human('alice', mode='manual')
            ledger.complete_manual_human('alice', claim['claim_id'])
            self.assertEqual([item['number'] for item in ledger.queue_snapshot()['waiting']],
                             [1, 3, 2, 4, 5])
            ledger.close()

    def test_login_followup_is_next_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'tasks.db'
            ledger = Ledger(path)
            accounts, _ = parse_accounts('\n'.join(
                ROW.replace('person@', f'person{i}@') for i in range(2)))
            ledger.import_accounts(accounts)
            for account in accounts:
                ledger.enqueue_job(account.email, 'activation')
            first = ledger.pop_job()
            self.assertEqual(first['email'], accounts[0].email)
            ledger.enqueue_login_followup(accounts[0].email)
            ledger.finish_job(first['id'])
            self.assertEqual([item['kind'] for item in ledger.queue_snapshot()['waiting']],
                             ['login', 'activation'])
            ledger.close()
            ledger = Ledger(path)
            self.assertEqual(ledger.pop_job()['kind'], 'login')
            ledger.close()

    def test_one_queue_assigns_distinct_intake_jobs_before_activation(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            accounts, _ = parse_accounts('\n'.join(
                ROW.replace('person@', f'person{i}@') for i in range(2)))
            ledger.import_accounts(accounts)
            ledger.enqueue_job(accounts[0].email, 'activation')
            ledger.enqueue_intake_batch([account.email for account in accounts])
            first = ledger.pop_job(intake_only=True)
            second = ledger.pop_job(intake_only=True)
            self.assertEqual((first['kind'], second['kind']), ('intake', 'intake'))
            self.assertNotEqual(first['email'], second['email'])
            self.assertIsNone(ledger.pop_job(intake_only=True))
            self.assertIsNone(ledger.pop_job())
            ledger.finish_job(first['id'])
            self.assertEqual(ledger.pop_job()['kind'], 'activation')
            ledger.close()

    def test_finished_login_check_remains_visible_in_queue_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            account = parse_accounts(ROW)[0][0]
            ledger.import_accounts([account])
            ledger.enqueue_job(account.email, 'login')
            job = ledger.pop_job()
            ledger.progress(account.email, login='review')
            ledger.note(account.email, '登录页面未能明确确认结果，请人工核对。')
            ledger.finish_job(job['id'], 'done')
            queue = ledger.queue_snapshot()
            self.assertEqual(queue['waiting_count'], 0)
            self.assertEqual(queue['recent_login'][0]['number'], 1)
            self.assertEqual(queue['recent_login'][0]['login_status'], 'review')
            self.assertIn('人工核对', queue['recent_login'][0]['note'])
            ledger.close()

    def test_restart_recovers_unconfirmed_opened_activation_link(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'tasks.db'
            ledger = Ledger(path)
            account = parse_accounts(ROW)[0][0]
            ledger.import_accounts([account])
            ledger.set(account.email, 'human')
            claim = ledger.claim_next_human('alice', mode='manual')
            ledger.complete_manual_human('alice', claim['claim_id'])
            ledger.progress(account.email, activation='link_opened')
            job_id = ledger.db.execute("SELECT id FROM jobs WHERE kind='activation'").fetchone()[0]
            ledger.finish_job(job_id, 'review')
            ledger.close()
            ledger = Ledger(path)
            queue = ledger.queue_snapshot()
            self.assertEqual(queue['waiting_count'], 1)
            self.assertEqual(queue['waiting'][0]['number'], 1)
            self.assertEqual(queue['waiting'][0]['kind'], 'activation')
            ledger.close()

    def test_restart_keeps_activation_retry_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'tasks.db'
            ledger = Ledger(path)
            account = parse_accounts(ROW)[0][0]
            ledger.import_accounts([account])
            ledger.set(account.email, 'human')
            claim = ledger.claim_next_human('alice', mode='manual')
            ledger.complete_manual_human('alice', claim['claim_id'])
            job_id = ledger.db.execute("SELECT id FROM jobs WHERE kind='activation'").fetchone()[0]
            ledger.finish_job(job_id, 'queued', delay=300)
            original = ledger.queue_snapshot()['waiting'][0]['run_after']
            ledger.close()
            ledger = Ledger(path)
            self.assertEqual(ledger.queue_snapshot()['waiting'][0]['run_after'], original)
            ledger.close()

    def test_interrupted_activation_check_remains_resumable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'tasks.db'
            ledger = Ledger(path)
            accounts, _ = parse_accounts(ROW)
            ledger.add(accounts)
            ledger.set(accounts[0].email, 'filling')
            stamp = ledger.claim_submission(accounts[0].email)
            ledger.set(accounts[0].email, 'checking')
            ledger.close()
            ledger = Ledger(path)
            row = ledger.get(accounts[0].email)
            self.assertEqual(row['status'], 'review')
            self.assertEqual(row['submitted_at'], stamp)
            self.assertEqual(row['registration_status'], 'submitted')
            ledger.close()

    def test_lifecycle_progress_and_followup_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            accounts, _ = parse_accounts(ROW)
            ledger.add(accounts)
            ledger.progress(accounts[0].email, mail='usable', registration='submitted', activation='activated')
            self.assertEqual(ledger.set_followup([accounts[0].email], 'todo', '人工后续任务'), 1)
            row = ledger.get(accounts[0].email)
            self.assertEqual((row['mail_status'], row['registration_status'], row['activation_status'],
                              row['followup_status'], row['followup_note']),
                             ('usable', 'submitted', 'activated', 'todo', '人工后续任务'))
            exported = ledger.export_csv()
            self.assertIn('邮箱状态', exported)
            self.assertIn('投票任务', exported)
            ledger.progress(accounts[0].email, activation='review')
            with self.assertRaises(ValueError):
                ledger.set_followup([accounts[0].email], 'done')
            ledger.close()

    def test_old_database_migrates_lifecycle_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'tasks.db'
            db = sqlite3.connect(path)
            db.execute('''CREATE TABLE tasks (email TEXT PRIMARY KEY COLLATE NOCASE,
                status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', submitted_at TEXT,
                updated_at TEXT NOT NULL, verified_by TEXT NOT NULL DEFAULT '')''')
            db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?)',
                       ('old@example.com','success','旧记录','2026-01-01T00:00:00+08:00',
                        '2026-01-01T00:00:00+08:00','browser'))
            db.commit(); db.close()
            ledger = Ledger(path)
            row = ledger.get('old@example.com')
            self.assertEqual(row['registration_status'], 'confirmed')
            self.assertEqual(row['activation_status'], 'verified')
            self.assertEqual(row['login_status'], 'success')
            self.assertEqual(row['followup_status'], 'todo')
            ledger.close()


if __name__ == '__main__':
    unittest.main()
