import tempfile
import unittest
import sqlite3
import stat
from datetime import datetime, timedelta
from pathlib import Path

from core import (ACT_LABELS, LOGIN_LABELS, REG_LABELS, Ledger, TZ, csv_cell,
                  links_in, new_link, parse_accounts, valid_link, valid_password)
from link_import import delivery_page_url, valid_delivery_link


ROW = 'person@example.com----MAIL_SECRET----00000000-0000-0000-0000-000000000001----TOKEN_SECRET'


class CoreTests(unittest.TestCase):
    def test_displayed_stage_labels_are_three_clear_states(self):
        self.assertEqual(set(REG_LABELS.values()), {'未检查', '未注册', '已注册'})
        self.assertEqual(set(ACT_LABELS.values()), {'未检查', '未激活', '已激活'})
        self.assertEqual(set(LOGIN_LABELS.values()), {'未检查', '待检查', '登录正常'})
        self.assertEqual(REG_LABELS['submitted'], '未检查')

    def test_delivery_link_allowlist(self):
        good = 'https://mai.91kami.com/tq/#/cpd/detail?token=' + 'a' * 32
        direct = 'https://mai.91kami.com/cpd/' + 'a' * 32 + '.aspx'
        self.assertTrue(valid_delivery_link(good))
        self.assertTrue(valid_delivery_link(direct))
        self.assertEqual(delivery_page_url(direct), good.replace('/tq/#', '/tq/index.html#'))
        self.assertTrue(valid_delivery_link(good.replace('/tq/#', '/tq/index.html#')))
        for bad in (good.replace('https:', 'http:'), good.replace('mai.91kami.com', 'mai.91kami.com.evil.test'),
                    good.replace('/cpd/detail', '/cpd/other'), good + '&next=evil',
                    good.replace('token=', 'other='), direct + '?next=evil',
                    direct.replace('mai.91kami.com', 'mai.91kami.com.evil.test')):
            self.assertFalse(valid_delivery_link(bad))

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

    def test_new_link_excludes_history_and_wrong_dates(self):
        current = datetime.now(TZ)
        link = 'https://id.tvb.com/tc/email/verify/abc'
        msg = {'subject':'TVB 會員賬戶確認電郵','date':current.strftime('%Y/%m/%d %H:%M'),'preview':link}
        self.assertEqual(new_link([msg], set(), current.isoformat(), current), link)
        self.assertIsNone(new_link([msg], {link}, current.isoformat(), current))
        self.assertIsNone(new_link([dict(msg, subject='Other')], set(), current.isoformat(), current))
        self.assertIsNone(new_link([dict(msg, date=(current-timedelta(days=1)).strftime('%Y/%m/%d %H:%M'))], set(), current.isoformat(), current))
        with self.assertRaises(ValueError):
            new_link([msg], set(), (current-timedelta(days=4)).isoformat(), current)
        with self.assertRaises(ValueError):
            new_link([msg,dict(msg,preview='https://id.tvb.com/tc/email/verify/another')], set(), current.isoformat(), current)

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

    def test_interrupted_pre_submit_task_requeues(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'tasks.db'
            ledger = Ledger(path)
            accounts, _ = parse_accounts(ROW)
            ledger.add(accounts)
            ledger.set(accounts[0].email, 'human')
            ledger.close()
            ledger = Ledger(path)
            self.assertEqual(ledger.get(accounts[0].email)['status'], 'queued')
            ledger.close()

    def test_csv_formula_defense(self):
        self.assertEqual(csv_cell('=SUM(1,1)'), "'=SUM(1,1)")
        self.assertEqual(csv_cell('+person@example.com'), "'+person@example.com")
        self.assertEqual(csv_cell('person@example.com'), 'person@example.com')

    def test_bulk_5000_import_and_limit(self):
        rows = '\n'.join(ROW.replace('person@', f'person{i}@') for i in range(5000))
        accounts, duplicates = parse_accounts(rows)
        self.assertEqual((len(accounts), duplicates), (5000, 0))
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory)/'tasks.db')
            self.assertEqual(ledger.add(accounts), 5000)
            self.assertEqual(ledger.add(accounts), 0)
            self.assertEqual(len(ledger.rows()), 5000)
            ledger.close()
        with self.assertRaises(ValueError):
            parse_accounts(rows+'\n'+ROW)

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
            self.assertIn('后续人工任务', exported)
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
