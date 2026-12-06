#!/usr/bin/env python3
"""Loopback-only dashboard for the registration queue."""
import argparse
import gzip
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import tempfile
import threading
import time
import webbrowser
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

from automation import BrowserRuntime, Control, DemoRuntime, Engine, MAIL_URL, REGISTER_URL, TaskIssue
from human_portal import HumanSession, HumanSessionManager
from link_import import fetch_delivery_text, valid_delivery_link
from core import (ACT_LABELS, FOLLOWUP_LABELS, LABELS, LOGIN_LABELS, MAIL_LABELS, REG_LABELS,
                  Ledger, now, parse_accounts)

ROOT = Path(__file__).resolve().parent
TVB_PASSWORD = 'Chilam0827'
CHECK_STAGES = ('mail', 'registration', 'activation', 'login')
LINK_PAGE_SIZES = (200, 500, 1000)
LINK_SESSION_TTL = 900
ACTIVATION_RETRY_SECONDS = max(30, int(os.environ.get('TVB_ACTIVATION_RETRY_SECONDS', '300')))
INTAKE_RETRY_SECONDS = max(5, int(os.environ.get('TVB_INTAKE_RETRY_SECONDS', '5')))


def prerequisite_error(row, stage):
    if stage != 'mail' and row['mail_status'] != 'usable':
        return '邮箱检查尚未确认可用。'
    if stage == 'activation' and row['registration_status'] not in ('confirmed', 'existing'):
        return '注册尚未确认完成。'
    if stage == 'login' and row['registration_status'] != 'confirmed':
        return '注册尚未确认完成。'
    if stage == 'activation' and not row['submitted_at'] and row['registration_status'] != 'existing':
        return '缺少注册提交时间。'
    if stage == 'login' and row['activation_status'] not in ('activated', 'verified'):
        return '激活尚未确认完成。'
    return ''


class Service:
    @staticmethod
    def owner_label(owner):
        return '访客' if owner.startswith('guest:') else f'LKS 董事会成员 {owner}'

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
        self.mail_browser_process = None
        self.mail_browser_profile = None
        self.operation = None
        self.importing = False
        self.link_sessions = {}
        self.mail_opening = False
        self.human_sessions = HumanSessionManager()
        self.max_human_sessions = max(1, min(20, int(os.environ.get('TVB_MAX_HUMAN_SESSIONS', '4'))))
        self.browser_slots = threading.BoundedSemaphore(2)
        self.intake_control = Control()
        self.intake_active = ledger.has_active_intake()
        self.activation_timeout = 30
        self.background_engines = {}
        self.background_engine = None
        self.jobs_stop = threading.Event()
        self.jobs_pause = threading.Event()
        if os.environ.get('TVB_JOBS_PAUSED') == '1':
            self.jobs_pause.set()
        self.jobs_wake = threading.Event()
        self.jobs_workers = [threading.Thread(target=self.job_loop, daemon=True, name=f'tvb-job-{i+1}')
                             for i in range(2)]
        for worker in self.jobs_workers:
            worker.start()
        self.login_failures = {}

    def close(self):
        self.jobs_stop.set()
        self.jobs_wake.set()
        with self.lock:
            self.link_sessions.clear()
        with self.lock:
            for engine, _kind in self.background_engines.values():
                engine.control.stop.set()
        for worker in self.jobs_workers:
            worker.join(timeout=10)
        human_stopped = self.human_sessions.close()
        self.close_mail_browser()
        return not any(worker.is_alive() for worker in self.jobs_workers) and human_stopped

    def close_mail_browser(self):
        if self.mail_browser_process is not None:
            if self.mail_browser_process.poll() is None:
                self.mail_browser_process.terminate()
                try:
                    self.mail_browser_process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.mail_browser_process.kill()
                    self.mail_browser_process.wait(timeout=5)
            self.mail_browser_profile.cleanup()
        self.mail_browser_process = self.mail_browser_profile = None
        self.cdp_endpoint = None

    def job_loop(self):
        runtime = None
        while not self.jobs_stop.is_set():
            job = None
            try:
                if self.jobs_pause.is_set():
                    self.jobs_wake.wait(.5)
                    self.jobs_wake.clear()
                    continue
                with self.lock:
                    intake_paused = self.intake_active and self.intake_control.pause.is_set()
                if intake_paused:
                    self.jobs_wake.wait(.5)
                    self.jobs_wake.clear()
                    continue
                with self.browser_slots:
                    if self.jobs_stop.is_set():
                        break
                    with self.lock:
                        intake_only = self.intake_active
                    job = self.ledger.pop_job(intake_only=intake_only)
                    if job:
                        if runtime is None:
                            runtime = (DemoRuntime() if self.demo else BrowserRuntime(headless=True))
                            runtime.__enter__()
                        factory = lambda current=runtime: nullcontext(current)
                        if self.run_job(job, factory) and runtime is not None:
                            runtime.__exit__(None, None, None)
                            runtime = None
                if not job:
                    self.jobs_wake.wait(1)
                    self.jobs_wake.clear()
            except Exception:
                if runtime is not None:
                    try:
                        runtime.__exit__(None, None, None)
                    except Exception:
                        pass
                    runtime = None
                if job:
                    if job['kind'] == 'intake':
                        self.ledger.defer_queued_intake(INTAKE_RETRY_SECONDS)
                        self.ledger.finish_job(job['id'], 'queued', delay=INTAKE_RETRY_SECONDS)
                    else:
                        self.ledger.finish_job(job['id'], 'review')
                self.event('', 'error', '后台检查中断；详细异常已隐藏。')
                self.jobs_stop.wait(1)
            finally:
                if job and job['kind'] == 'intake':
                    with self.lock:
                        if self.intake_active and not self.ledger.has_active_intake():
                            self.intake_active = False
                            self.event('', 'finished', '本轮邮箱检查与入池已结束。')
        if runtime is not None:
            runtime.__exit__(None, None, None)

    def run_job(self, job, factory):
        account = self.credentials.get(job['email'].lower())
        if not account:
            self.ledger.finish_job(job['id'], 'review')
            return False
        row = self.ledger.get(account.email)
        if row['status'] == 'authenticating':
            self.ledger.finish_job(job['id'], 'queued', delay=5)
            return False
        if job['kind'] == 'intake':
            if row['submitted_at'] or row['status'] not in ('queued', 'failed', 'stopped'):
                self.ledger.discard_job(job['id'])
                return False
        else:
            unmet = prerequisite_error(row, job['kind'])
            if unmet:
                self.ledger.discard_job(job['id'])
                self.event(account.email, 'background_skipped', f'{job["kind"]}检查未启动：{unmet}')
                return False
        engine = Engine(self.ledger, self.event, factory)
        if job['kind'] == 'intake':
            engine.control.stop = self.intake_control.stop
            engine.control.pause = self.intake_control.pause
        with self.lock:
            self.background_engines[job['id']] = (engine, job['kind'])
            self.background_engine = engine
        stage_label = {'intake':'邮箱可用性与入池', 'mail':'邮箱状态','registration':'注册',
                       'activation':'激活','login':'登录'}[job['kind']]
        self.event(account.email, 'background', f'后台开始检查{stage_label}。')
        try:
            if job['kind'] == 'intake':
                engine.queue_usable_mailboxes([account])
                if engine.batch_halted:
                    self.ledger.defer_queued_intake(INTAKE_RETRY_SECONDS)
                    self.event('', 'intake_retry',
                               f'邮箱工具限制访问或浏览器异常；入池任务保留，{INTAKE_RETRY_SECONDS} 秒后重试。')
            else:
                engine.check([account], job['kind'], TVB_PASSWORD, interval=0,
                             activation_timeout=self.activation_timeout)
            row = self.ledger.get(account.email)
            if self.jobs_stop.is_set():
                self.ledger.finish_job(job['id'], 'queued' if job['kind'] == 'intake' else 'review')
            elif job['kind'] == 'intake':
                self.ledger.finish_job(job['id'], 'queued' if engine.batch_halted else 'done',
                                       delay=INTAKE_RETRY_SECONDS if engine.batch_halted else 0)
            elif engine.runtime_error and job['kind'] == 'activation':
                if row['activation_status'] in ('activated', 'verified'):
                    if row['login_status'] != 'success':
                        self.ledger.enqueue_login_followup(account.email)
                    self.ledger.finish_job(job['id'])
                else:
                    self.ledger.note(account.email,
                                     '本轮浏览器或邮箱工具检查中断；未判定激活失败，稍后自动重试。')
                    self.ledger.finish_job(job['id'], 'queued', delay=ACTIVATION_RETRY_SECONDS)
                    self.event(account.email, 'activation_retry', '激活检查中断，已安排自动复查。')
            elif (job['kind'] == 'activation' and row['status'] == 'awaiting_email'
                  and row['activation_status'] in ('awaiting_email', 'link_found', 'link_opened')):
                self.ledger.finish_job(job['id'], 'queued', delay=ACTIVATION_RETRY_SECONDS)
                if row['activation_status'] in ('link_found', 'link_opened'):
                    self.ledger.note(account.email, '已发现激活邮件，尚未确认成功；后台已安排复查。')
                    self.event(account.email, 'activation_retry', '激活结果未确认，已安排下一次检查。')
            elif engine.runtime_error:
                if job['kind'] == 'login':
                    self.ledger.progress(account.email, login='review')
                    self.ledger.note(account.email, '登录检查中断，未确认结果；可再次提交检查。')
                    self.event(account.email, 'login_review', '登录检查中断，等待重新检查。')
                self.ledger.finish_job(job['id'], 'review')
            elif job['kind'] == 'activation' and row['activation_status'] == 'review':
                self.ledger.finish_job(job['id'], 'review')
            else:
                self.ledger.finish_job(job['id'], 'done')
        finally:
            with self.lock:
                self.background_engines.pop(job['id'], None)
                self.background_engine = next((item[0] for item in self.background_engines.values()), None)
                if job['kind'] == 'intake' and self.intake_active and not self.ledger.has_active_intake():
                    self.intake_active = False
                    self.event('', 'finished', '本轮邮箱检查与入池已结束。')
        return engine.runtime_error

    def human_candidates(self):
        return self.ledger.human_candidates()

    def claim_human(self, owner, email=None):
        if email is not None and (not isinstance(email, str) or not email.strip()):
            raise ValueError('请选择待验证账号。')
        with self.lock:
            existing = self.ledger.human_claim(owner)
            if not existing and self.human_sessions.active_count() >= self.max_human_sessions:
                raise ValueError('当前认证窗口已满，请稍后再领取。')
            claim = self.ledger.claim_next_human(owner, email)
            if not claim:
                return None
            if not self.human_sessions.get(claim['claim_id']):
                account = self.credentials.get(claim['email'].lower())
                if not account:
                    self.ledger.release_human_claim(owner, claim['claim_id'], '缺少邮箱凭据，已放回队列。')
                    return None
                session = HumanSession(self.ledger, account, claim, TVB_PASSWORD, self.demo,
                                       self.event, lambda _email:self.jobs_wake.set(),
                                       self.human_sessions.remove)
                try:
                    self.human_sessions.start(session)
                except Exception:
                    self.ledger.release_human_claim(owner, claim['claim_id'], '认证页面启动失败，已放回队列。')
                    raise ValueError('认证页面未能启动，请稍后重试。') from None
                self.event(account.email, 'authenticating', f'已由{self.owner_label(owner)}领取，开始 5 分钟认证。')
            return {'claim_id':claim['claim_id'], 'email':claim['email'],
                    'number':self.ledger.get(claim['email'])['number'],
                    'deadline':claim['deadline'], 'phase':claim['phase'],
                    'server_now':time.time()}

    def human_current(self, owner, claim_id=None):
        claim = self.ledger.human_claim(owner, claim_id)
        if not claim:
            return None
        session = self.human_sessions.get(claim['claim_id'])
        return {'claim_id':claim['claim_id'], 'email':claim['email'],
                'number':self.ledger.get(claim['email'])['number'],
                'deadline':claim['deadline'], 'phase':claim['phase'],
                'server_now':time.time(),
                'demo':self.demo,
                'session':session.snapshot() if session else {'state':'starting','has_frame':False}}

    def human_input(self, owner, claim_id, command):
        if not self.ledger.human_claim(owner, claim_id):
            raise ValueError('认证会话不存在或不属于当前浏览器。')
        session = self.human_sessions.get(claim_id)
        if not session:
            raise ValueError('认证页面正在准备，请稍候。')
        session.input(command)

    def human_frame(self, owner, claim_id):
        if not self.ledger.human_claim(owner, claim_id):
            return None
        session = self.human_sessions.get(claim_id)
        return session.image() if session else None

    def human_release(self, owner, claim_id):
        if not self.ledger.release_human_claim(owner, claim_id):
            raise ValueError('当前认证不能放回队列。')
        self.human_sessions.stop(claim_id)
        self.event('', 'human_released', f'{self.owner_label(owner)}已放回一个待认证账号。')

    def human_demo_complete(self, owner, claim_id):
        if not self.demo or not self.ledger.human_claim(owner, claim_id):
            raise ValueError('认证会话不可用。')
        session = self.human_sessions.get(claim_id)
        if not session:
            raise ValueError('认证页面正在准备，请稍候。')
        session.demo_complete()

    def manual_claim_view(self, claim):
        if not claim:
            return None
        return {'claim_id': claim['claim_id'], 'email': claim['email'],
                'number': self.ledger.get(claim['email'])['number'],
                'password': TVB_PASSWORD, 'register_url': REGISTER_URL,
                'deadline': claim['deadline'], 'server_now': time.time()}

    def manual_current(self, owner):
        return self.manual_claim_view(self.ledger.human_claim(owner, mode='manual'))

    def manual_claim(self, owner):
        with self.lock:
            current = self.ledger.human_claim(owner, mode='manual')
            claim = self.ledger.claim_next_human(owner, mode='manual')
            if claim and not current:
                self.event(claim['email'], 'manual_claim', f'{self.owner_label(owner)}已领取，等待手动提交注册。')
            return self.manual_claim_view(claim)

    def manual_release(self, owner, claim_id):
        if not self.ledger.release_human_claim(owner, claim_id,
                '成员暂不处理，已放回手动注册队列。', mode='manual'):
            raise ValueError('任务已结束或不属于当前操作员。')
        self.event('', 'manual_release', f'{self.owner_label(owner)}已放回一个手动注册任务。')

    def manual_complete_next(self, owner, claim_id):
        with self.lock:
            completed = self.ledger.complete_manual_human(owner, claim_id)
            if not completed['already_completed']:
                self.event(completed['email'], 'manual_complete',
                           f'{self.owner_label(owner)}已确认手动提交注册；激活检查已入队。')
            self.jobs_wake.set()
            current = self.ledger.human_claim(owner, mode='manual')
            next_claim = self.ledger.claim_next_human(owner, mode='manual')
            if next_claim and not current:
                self.event(next_claim['email'], 'manual_claim', f'{self.owner_label(owner)}已领取下一个手动注册任务。')
            return {'completed_email': completed['email'],
                    'claim': self.manual_claim_view(next_claim)}

    def operator_login(self, name, password):
        with self.lock:
            failures = self.login_failures.get(name, [])
            failures = [stamp for stamp in failures if time.monotonic() - stamp < 300]
            if len(failures) >= 5:
                raise ValueError('登录尝试过多，请 5 分钟后再试。')
        token = self.ledger.login_operator(name, password)
        if not token:
            with self.lock:
                self.login_failures[name] = failures + [time.monotonic()]
            raise ValueError('用户名或密码不正确。')
        with self.lock:
            self.login_failures.pop(name, None)
        return token

    def running(self):
        return self.worker_active or self.intake_active

    def launch_worker(self, engine, operation, work):
        """Call with self.lock held; reserve a browser slot for the manual worker."""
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
                    self.engine.resume_human(account, TVB_PASSWORD, defer_activation=True)
                except Exception:
                    self.event(account.email, 'error', '人机验证任务中断；进度已保留。')

    def work_loop(self, work):
        try:
            with self.browser_slots:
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
            active = self.engine if self.engine and self.engine.current else next(
                (engine for engine, kind in self.background_engines.values()
                 if kind == 'intake' and engine.current), None)
            activity = active.activity if active else ''
            if not activity and self.intake_active:
                next_run = self.ledger.next_intake_run_after()
                if next_run and next_run > time.time():
                    seconds = max(1, int(next_run - time.time() + .999))
                    wait = f'{seconds} 秒' if seconds < 60 else f'{(seconds + 59) // 60} 分钟'
                    activity = f'邮箱工具暂时限制访问，约 {wait}后恢复入池'
            return {'demo': self.demo, 'running': self.running(), 'importing': self.importing,
                    'tvb_password': TVB_PASSWORD,
                    'mail_opening': self.mail_opening,
                    'operation': self.operation or ('register' if self.intake_active else None),
                    'paused': self.intake_control.pause.is_set() if self.intake_active else bool(
                        self.engine and self.engine.control.pause.is_set()),
                    'current': active.current if active else None,
                    'current_activity': activity,
                    'background_jobs': self.ledger.job_counts(),
                    'background_paused': self.jobs_pause.is_set(),
                    'rebuild_activation_supported': True,
                    'queue': self.queue_snapshot(),
                    'members': self.ledger.operator_stats(),
                    'rows': rows, 'events': list(self.events)}

    def queue_snapshot(self):
        with self.lock:
            queue = self.ledger.queue_snapshot()
            active_engines = [engine for engine, _kind in self.background_engines.values()]
            if self.background_engine and self.background_engine not in active_engines:
                active_engines.append(self.background_engine)
            for engine in active_engines:
                if engine.current:
                    for item in queue['running']:
                        if item['mode'] == 'background' and item['email'] == engine.current:
                            item['detail'] = engine.activity
            if self.engine and self.engine.current:
                row = self.ledger.get(self.engine.current)
                if row:
                    queue['running'].insert(0, {'number':row['number'], 'email':row['email'],
                        'kind':self.operation or 'registration', 'state':'running',
                        'owner':None, 'mode':'batch', 'detail':self.engine.activity})
                    queue['running_count'] += 1
            return queue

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
            raise ValueError('请输入 91kami 或 weiruan 的完整提货链接。')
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

    def prepare_link_pages(self, url, page_size=500):
        if not valid_delivery_link(url):
            raise ValueError('请输入 91kami 或 weiruan 的完整提货链接。')
        if type(page_size) is not int or page_size not in LINK_PAGE_SIZES:
            raise ValueError('每页数量只能选 200、500 或 1000。')
        with self.lock:
            if self.running() or self.importing or self.mail_opening:
                raise ValueError('请等待当前任务结束后再读取链接。')
            self.importing = True
        try:
            text = fetch_delivery_text(url, self.cdp_endpoint, self.dashboard_url)
            accounts, duplicates = parse_accounts(text)
            pages = (len(accounts) + page_size - 1) // page_size
            token = secrets.token_urlsafe(24)
            with self.lock:
                self._prune_link_sessions()
                if len(self.link_sessions) >= 3:
                    oldest = min(self.link_sessions, key=lambda key: self.link_sessions[key]['expires_at'])
                    del self.link_sessions[oldest]
                self.link_sessions[token] = {'accounts': accounts, 'duplicates': duplicates,
                                             'page_size': page_size, 'pages': pages,
                                             'imported': set(), 'expires_at': time.monotonic() + LINK_SESSION_TTL}
            return {'token': token, 'total': len(accounts), 'duplicates': duplicates,
                    'page_size': page_size, 'pages': pages, 'imported_pages': []}
        finally:
            with self.lock:
                self.importing = False

    def _prune_link_sessions(self):
        expired = [token for token, session in self.link_sessions.items()
                   if session['expires_at'] <= time.monotonic()]
        for token in expired:
            del self.link_sessions[token]

    def import_link_page(self, token, page):
        if not isinstance(token, str) or type(page) is not int:
            raise ValueError('分页导入会话无效，请重新读取链接。')
        with self.lock:
            self._prune_link_sessions()
            session = self.link_sessions.get(token)
            if not session or not 1 <= page <= session['pages']:
                raise ValueError('分页导入会话已失效，请重新读取链接。')
            if self.running() or self.importing or self.mail_opening:
                raise ValueError('请等待当前任务结束后再导入。')
            start = (page - 1) * session['page_size']
            accounts = session['accounts'][start:start + session['page_size']]
            if page in session['imported']:
                return {'page': page, 'pages': session['pages'], 'loaded': len(accounts),
                        'added': 0, 'already_imported': True,
                        'imported_pages': sorted(session['imported'])}
            self.importing = True
            try:
                added = self.ledger.import_accounts(accounts)
                for account in accounts:
                    self.credentials[account.email.lower()] = account
                session['imported'].add(page)
                session['expires_at'] = time.monotonic() + LINK_SESSION_TTL
                self.event('', 'imported', f'链接第 {page}/{session["pages"]} 页已保存 {len(accounts)} 个邮箱；新增 {added} 个任务。')
                return {'page': page, 'pages': session['pages'], 'loaded': len(accounts),
                        'added': added, 'already_imported': False,
                        'imported_pages': sorted(session['imported'])}
            finally:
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
            timeout = payload.get('timeout', 180)
            if type(timeout) is not int or not 30 <= timeout <= 900:
                raise ValueError('收信等待时间应为 30–900 秒。')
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
                    eligible = (row['activation_status'] not in ('activated', 'verified')
                                and not prerequisite_error(row, 'activation'))
                if eligible:
                    if key in self.credentials:
                        accounts.append(self.credentials[key])
                    else:
                        missing_credentials = True
            if not accounts:
                if missing_credentials:
                    raise ValueError('账号只有进度记录，尚未加载邮箱凭据。请导入完整的“邮箱----邮箱密码----Client ID----刷新令牌”后再开始。')
                raise ValueError('当前账号状态不适合此操作；已提交的账号不会再次注册，可尝试“继续待激活账号”。')
            if mode == 'new':
                self.intake_control = Control()
                self.ledger.enqueue_intake_batch([account.email for account in accounts])
                self.intake_active = True
            else:
                self.activation_timeout = timeout
                for account in accounts:
                    self.ledger.enqueue_job(account.email, 'activation')
            self.jobs_wake.set()
            action = '邮箱检查与入池' if mode == 'new' else '激活检查'
            self.event('', 'started', f'已开始 {len(accounts)} 个账号的{action}。' +
                       ('当前为模拟演示。' if self.demo else ''))
            return {'count': len(accounts)}

    def check(self, payload):
        with self.lock:
            stage = payload.get('stage')
            if stage not in CHECK_STAGES:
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
            queued = skipped = already_confirmed = 0
            for account in accounts:
                row = self.ledger.get(account.email)
                if stage == 'activation' and row['activation_status'] in ('activated', 'verified'):
                    self.ledger.ensure_activated_status(account.email)
                    already_confirmed += 1
                    continue
                if prerequisite_error(row, stage):
                    skipped += 1
                    continue
                self.ledger.enqueue_job(account.email, stage)
                queued += 1
            if queued:
                self.jobs_wake.set()
            stage_name = {'mail':'邮箱状态', 'registration':'注册', 'activation':'激活', 'login':'登录'}[stage]
            self.event('', 'started', f'已将 {queued} 个账号的{stage_name}检查加入后台队列；'
                       f'已确认 {already_confirmed} 个激活状态；跳过 {skipped} 个前置状态未完成的账号。')
            return {'count': queued, 'skipped': skipped, 'already_confirmed': already_confirmed}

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
            if key in self.pending_human or (self.worker_active and self.operation == 'human'
                                             and self.engine.current == account.email):
                return {'queued': True}
            queued = self.worker_active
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
            account = self.credentials[email.lower()]
            self.mail_opening = True
        try:
            if not self.cdp_endpoint:
                process, profile, endpoint = launch_control_browser(self.dashboard_url)
                if not endpoint:
                    raise ValueError('无法打开任务浏览器，请检查本机 Chromium 是否安装并允许窗口打开。')
                self.mail_browser_process = process
                self.mail_browser_profile = profile
                self.cdp_endpoint = endpoint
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
        except ValueError as exc:
            self.event(account.email, 'mail_error', str(exc))
            raise
        except Exception:
            self.close_mail_browser()
            message = '无法连接任务浏览器，请重试“查看邮件”；工具会重新打开浏览器窗口。'
            self.event(account.email, 'mail_error', message)
            raise ValueError(message) from None
        finally:
            with self.lock:
                self.mail_opening = False

    def action(self, action, payload):
        with self.lock:
            if action == 'clear_credentials':
                if (self.running() or self.importing or self.mail_opening
                        or self.background_engines or self.human_sessions.active_count()):
                    raise ValueError('请等待后台检查和人工认证结束后再删除凭据。')
                self.ledger.clear_accounts()
                self.credentials.clear()
                return {}
            if action == 'set_followup':
                emails = payload.get('emails', [])
                if not isinstance(emails, list):
                    raise ValueError('账号选择格式不正确。')
                count = self.ledger.set_followup(emails, payload.get('status'), payload.get('note', ''))
                self.event('', 'followup', f'已更新 {count} 个账号的投票任务。')
                return {'count': count}
            if action == 'confirm_activation':
                emails = payload.get('emails')
                if payload.get('confirmed') is not True:
                    raise ValueError('请先确认账号已激活。')
                if isinstance(emails, list) and self.engine and self.engine.current and any(
                        isinstance(email, str) and email.lower() == self.engine.current.lower() for email in emails):
                    raise ValueError('该账号正在批量处理中，请稍后再确认。')
                count = self.ledger.confirm_manual_activation(emails)
                if count:
                    self.jobs_wake.set()
                self.event('', 'activation_confirmed', f'用户确认 {count} 个账号已手动激活。')
                return {'count': count}
            if action == 'rebuild_activation_queue':
                if not self.jobs_pause.is_set() or self.background_engines:
                    raise ValueError('请先暂停后台队列，等待当前检查完成。')
                counts = self.ledger.rebuild_activation_queue()
                self.event('', 'background_queue',
                           f'已按邮箱编号重建 {counts["activation"]} 个待激活任务，'
                           f'穿插 {counts["login"]} 个既有账号的登录检查。')
                return counts
            if action in ('pause_background', 'resume_background'):
                if action == 'pause_background':
                    self.jobs_pause.set()
                else:
                    self.jobs_pause.clear()
                    self.jobs_wake.set()
                self.event('', 'background_queue',
                           '后台任务队列已暂停。' if self.jobs_pause.is_set() else '后台任务队列已继续。')
                return {'paused': self.jobs_pause.is_set()}
            if not self.running():
                raise ValueError('没有正在运行的任务。')
            control = self.engine.control if self.worker_active and self.engine else None
            if action == 'pause':
                if self.intake_active:
                    self.intake_control.pause.set()
                if control:
                    control.pause.set()
            elif action == 'resume':
                self.intake_control.pause.clear()
                if control:
                    control.pause.clear()
                self.jobs_wake.set()
            elif action == 'stop':
                if self.intake_active:
                    self.intake_control.stop.set()
                    self.intake_control.pause.clear()
                    cancelled = self.ledger.cancel_queued_intake()
                    if not self.ledger.has_active_intake():
                        self.intake_active = False
                    self.event('', 'stopped', f'已取消 {cancelled} 个待执行的邮箱入池任务。')
                if control:
                    control.stop.set()
                    control.pause.clear()
                self.jobs_wake.set()
            elif action == 'skip':
                active = self.engine if control and self.engine.current else next(
                    (engine for engine, kind in self.background_engines.values()
                     if kind == 'intake' and engine.current), None)
                if not active:
                    raise ValueError('当前没有可跳过的账号。')
                active.control.skip.set()
                active.control.pause.clear()
            elif action == 'focus':
                if not control:
                    raise ValueError('当前没有可显示的手动任务浏览器。')
                control.focus.set()
            elif action == 'demo_continue' and self.demo:
                if not control:
                    raise ValueError('当前没有手动认证任务。')
                control.demo_continue.set()
            elif action == 'confirm_success':
                email = self.engine.current if control else None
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

    def __init__(self, address, service, public_origin=None, handler_class=None):
        self.service, self.token = service, secrets.token_urlsafe(32)
        super().__init__(address, handler_class or Handler)
        self.origin = public_origin or f'http://127.0.0.1:{self.server_port}'


class Handler(BaseHTTPRequestHandler):
    server_version = 'LocalQueue/2'

    def log_message(self, *args):
        pass  # Request paths/headers may contain tokens. Never log them.

    def reply(self, status, data, kind='application/json; charset=utf-8', attachment=False, headers=None):
        if isinstance(data, (dict, list)):
            data = json.dumps(data, ensure_ascii=False).encode('utf-8')
        elif isinstance(data, str):
            data = data.encode('utf-8')
        compressed = len(data) >= 32_768 and 'gzip' in self.headers.get('Accept-Encoding', '').lower()
        if compressed:
            data = gzip.compress(data, compresslevel=5)
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(data)))
        if compressed:
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
        if attachment:
            self.send_header('Content-Disposition', 'attachment; filename="tvb-results.csv"')
        for key, value in (headers or {}).items():
            self.send_header(key, value)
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
        if self.headers.get('Sec-Fetch-Site', 'none') not in ('none', 'same-origin'):
            self.reply(403, {'error': '来源不匹配。'})
            return False
        return True

    def operator_token(self):
        try:
            cookie = SimpleCookie()
            cookie.load(self.headers.get('Cookie', ''))
            return cookie['tvb_operator'].value if 'tvb_operator' in cookie else ''
        except Exception:
            return ''

    def operator(self):
        return self.server.service.ledger.operator_for_token(self.operator_token())

    def operator_required(self):
        name = self.operator()
        if not name:
            self.reply(401, {'error':'请先登录人工验证区。'})
        return name

    def guest_owner(self):
        try:
            cookie = SimpleCookie()
            cookie.load(self.headers.get('Cookie', ''))
            value = cookie['tvb_guest'].value if 'tvb_guest' in cookie else ''
            guest_id, signature = value.rsplit('.', 1)
            if not 20 <= len(guest_id) <= 64:
                return None
            expected = hmac.new(self.server.token.encode(), guest_id.encode(), hashlib.sha256).hexdigest()
            return 'guest:' + guest_id if hmac.compare_digest(signature, expected) else None
        except (KeyError, ValueError):
            return None

    def browser_owner_required(self):
        owner = self.guest_owner() or self.operator()
        if not owner:
            self.reply(401, {'error':'验证会话已失效，请返回列表重新进入。'})
        return owner

    def do_GET(self):
        path = urlsplit(self.path).path
        is_human = path.startswith('/api/human/') or path == '/human' or path.startswith('/human/session/')
        if not self.allowed(auth=path.startswith('/api/') and not is_human):
            return
        if path == '/api/human/me':
            owner = self.operator_required()
            if owner:
                self.reply(200, {'name':owner})
        elif path == '/api/human/list':
            owner = self.browser_owner_required()
            if owner:
                self.reply(200, {'items':self.server.service.human_candidates()})
        elif path == '/api/human/current':
            owner = self.browser_owner_required()
            if owner:
                self.reply(200, {'claim':self.server.service.human_current(owner)})
        elif path == '/api/human/manual/current':
            owner = self.operator_required()
            if owner:
                self.reply(200, {'claim':self.server.service.manual_current(owner)})
        elif path == '/api/human/manual/stats':
            owner = self.operator_required()
            if owner:
                self.reply(200, self.server.service.ledger.member_stats(owner))
        elif path.startswith('/api/human/frame/'):
            owner = self.browser_owner_required()
            if owner:
                claim_id = path.rsplit('/', 1)[-1]
                frame = self.server.service.human_frame(owner, claim_id)
                if frame:
                    self.reply(200, frame, 'image/jpeg')
                else:
                    self.reply(204, b'')
        elif path == '/api/state':
            self.reply(200, self.server.service.snapshot())
        elif path == '/api/queue':
            self.reply(200, {'queue': self.server.service.queue_snapshot()})
        elif path == '/api/export':
            self.reply(200, self.server.service.ledger.export_csv(), 'text/csv; charset=utf-8', True)
        elif path in ('/', '/app.js', '/style.css', '/lifecycle.css'):
            filename, mime = {'/': ('index.html', 'text/html; charset=utf-8'),
                              '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                              '/style.css': ('style.css', 'text/css; charset=utf-8'),
                              '/lifecycle.css': ('lifecycle.css', 'text/css; charset=utf-8')}[path]
            self.reply(200, (ROOT / 'web' / filename).read_bytes(), mime)
        elif path in ('/human', '/human.js', '/human.css', '/manual', '/manual.js', '/manual.css') or path.startswith('/human/session/'):
            if path == '/human':
                filename, mime = 'human.html', 'text/html; charset=utf-8'
            elif path == '/manual':
                filename, mime = 'manual.html', 'text/html; charset=utf-8'
            elif path == '/manual.js':
                filename, mime = 'manual.js', 'text/javascript; charset=utf-8'
            elif path == '/manual.css':
                filename, mime = 'manual.css', 'text/css; charset=utf-8'
            elif path.startswith('/human/session/'):
                filename, mime = 'human-session.html', 'text/html; charset=utf-8'
            elif path == '/human.js':
                filename, mime = 'human.js', 'text/javascript; charset=utf-8'
            else:
                filename, mime = 'human.css', 'text/css; charset=utf-8'
            self.reply(200, (ROOT / 'web' / filename).read_bytes(), mime)
        else:
            self.reply(404, {'error': '页面不存在。'})

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self.allowed(auth=not path.startswith('/api/human/')):
            return
        try:
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                raise ValueError('请求格式不正确。')
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                raise ValueError('请求长度不正确。') from None
            if not 0 < length <= 25_100_000:
                raise ValueError('请求过大或为空。')
            self.connection.settimeout(15)
            payload = json.loads(self.rfile.read(length).decode('utf-8'))
            if not isinstance(payload, dict):
                raise ValueError('请求格式不正确。')
            service = self.server.service
            if path == '/api/human/guest':
                owner = self.guest_owner()
                guest_id = owner.removeprefix('guest:') if owner else secrets.token_urlsafe(24)
                signature = hmac.new(self.server.token.encode(), guest_id.encode(), hashlib.sha256).hexdigest()
                secure = '; Secure' if self.server.origin.startswith('https://') else ''
                self.reply(200, {'name':'访客'}, headers={'Set-Cookie':
                    f'tvb_guest={guest_id}.{signature}; HttpOnly; SameSite=Strict; Path=/; Max-Age=3600{secure}'})
                return
            if path == '/api/human/login':
                token = service.operator_login(payload.get('name'), payload.get('password'))
                secure = '; Secure' if self.server.origin.startswith('https://') else ''
                self.reply(200, {'ok':True}, headers={'Set-Cookie':
                    f'tvb_operator={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200{secure}'})
                return
            if path == '/api/human/logout':
                service.ledger.logout_operator(self.operator_token())
                self.reply(200, {'ok':True}, headers={'Set-Cookie':
                    'tvb_operator=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0'})
                return
            if path.startswith('/api/human/'):
                owner = (self.operator_required() if path.startswith('/api/human/manual/')
                         else self.browser_owner_required())
                if not owner:
                    return
                if path == '/api/human/claim':
                    result = {'claim':service.claim_human(owner, payload.get('email'))}
                elif path == '/api/human/release':
                    service.human_release(owner, payload.get('claim_id'))
                    result = {}
                elif path == '/api/human/input':
                    service.human_input(owner, payload.get('claim_id'), payload.get('command'))
                    result = {}
                elif path == '/api/human/demo-complete':
                    service.human_demo_complete(owner, payload.get('claim_id'))
                    result = {}
                elif path == '/api/human/manual/claim':
                    result = {'claim':service.manual_claim(owner)}
                elif path == '/api/human/manual/release':
                    service.manual_release(owner, payload.get('claim_id'))
                    result = {}
                elif path == '/api/human/manual/next':
                    result = service.manual_complete_next(owner, payload.get('claim_id'))
                else:
                    self.reply(404, {'error':'接口不存在。'})
                    return
            elif path == '/api/import':
                result = service.import_text(payload.get('text'))
            elif path == '/api/import-link':
                result = service.import_link(payload.get('url'))
            elif path == '/api/import-link/prepare':
                result = service.prepare_link_pages(payload.get('url'), payload.get('page_size', 500))
            elif path == '/api/import-link/page':
                result = service.import_link_page(payload.get('token'), payload.get('page'))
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
            elif path == '/api/operators':
                service.ledger.add_operator(payload.get('name'), payload.get('password'))
                service.event('', 'operator', '已创建或更新 LKS 董事会成员账号。')
                result = {}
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


class HumanAPIHandler(Handler):
    """Public listener serves the dashboard and member-owned verification sessions."""

    GET_PATHS = frozenset(('/api/human/me', '/api/human/list', '/api/human/current',
                           '/api/human/manual/current',
                           '/api/human/manual/stats',
                           '/api/state', '/api/queue', '/api/export'))
    POST_PATHS = frozenset(('/api/human/login', '/api/human/logout',
                            '/api/human/guest',
                            '/api/human/claim', '/api/human/release', '/api/human/input',
                            '/api/human/manual/claim', '/api/human/manual/release',
                            '/api/human/manual/next', '/api/import', '/api/import-link',
                            '/api/import-link/prepare', '/api/import-link/page',
                            '/api/start', '/api/check', '/api/action', '/api/operators'))

    def allowed(self, auth=False):
        return super().allowed(auth=False)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path not in self.GET_PATHS and not path.startswith('/api/human/frame/'):
            self.reply(404, {'error': '页面不存在。'})
            return
        super().do_GET()

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in self.POST_PATHS:
            self.reply(404, {'error': '接口不存在。'})
            return
        super().do_POST()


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


def local_origin(value):
    """Accept an HTTP origin only for a named loopback host reached by SSH."""
    try:
        origin = urlsplit(value)
        port = origin.port
    except ValueError:
        raise ValueError('本机访问地址格式不正确。') from None
    if (origin.scheme != 'http' or not origin.hostname
            or not origin.hostname.endswith('.localhost')
            or not origin.hostname[:-len('.localhost')]
            or port is None or origin.username or origin.password
            or origin.path not in ('', '/') or origin.query or origin.fragment):
        raise ValueError('本机访问地址应为 http://名称.localhost:端口。')
    return value.rstrip('/')


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument('--demo', action='store_true', help='不连接第三方的界面演示')
    p.add_argument('--no-open', action='store_true')
    p.add_argument('--port', type=int, default=0)
    p.add_argument('--human-port', type=int, default=None,
                   help='只提供人工验证接口的本机端口，供 Tunnel 转发')
    p.add_argument('--human-origin', default=None,
                   help='Vercel 验证网页的固定 HTTPS 地址')
    p.add_argument('--data-dir', type=Path, default=None)
    origin_options = p.add_mutually_exclusive_group()
    origin_options.add_argument('--public-origin', default=None,
                                help='反向代理的 HTTPS 地址，例如 https://example.com；服务仍只监听本机')
    origin_options.add_argument('--local-origin', default=None,
                                help='经 SSH 隧道访问的 Mac 本机地址，例如 http://tvb-mail.localhost:18765')
    args = p.parse_args()
    if (args.human_port is None) != (args.human_origin is None):
        p.error('--human-port 和 --human-origin 必须一起设置。')
    if args.human_port is not None and not 1 <= args.human_port <= 65535:
        p.error('--human-port 必须是 1–65535 的端口。')
    if args.human_origin and (args.public_origin or args.local_origin):
        p.error('独立人工验证接口不能与管理面板的公网地址选项同时使用。')
    if args.public_origin:
        origin = urlsplit(args.public_origin)
        if (origin.scheme != 'https' or not origin.netloc or origin.path not in ('','/')
                or origin.query or origin.fragment or origin.username or origin.password):
            p.error('--public-origin 需要不带路径的 HTTPS 地址。')
        args.public_origin = args.public_origin.rstrip('/')
    if args.local_origin:
        try:
            args.local_origin = local_origin(args.local_origin)
        except ValueError as exc:
            p.error(str(exc))
    if args.human_origin:
        origin = urlsplit(args.human_origin)
        if (origin.scheme != 'https' or not origin.netloc or origin.path not in ('','/')
                or origin.query or origin.fragment or origin.username or origin.password):
            p.error('--human-origin 需要不带路径的 HTTPS 地址。')
        args.human_origin = args.human_origin.rstrip('/')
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
    server = Server(('127.0.0.1', args.port), service,
                    public_origin=args.public_origin or args.local_origin)
    human_server = (Server(('127.0.0.1', args.human_port), service,
                           public_origin=args.human_origin, handler_class=HumanAPIHandler)
                    if args.human_port is not None else None)
    if human_server:
        human_server.token = server.token
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    human_thread = (threading.Thread(target=human_server.serve_forever, daemon=True)
                    if human_server else None)
    server_thread.start()
    if human_thread:
        human_thread.start()
    link = server.origin + '/'
    service.dashboard_url = link
    dashboard_link_file = data / 'current-dashboard.url'
    dashboard_link_file.parent.mkdir(parents=True, exist_ok=True)
    dashboard_link_file.write_text(link + '\n', encoding='utf-8')
    dashboard_link_file.chmod(0o600)
    browser_process = browser_profile = None
    print('TVB 批量注册工具已启动。' + ('【模拟演示，不会注册真实账号】' if args.demo else ''))
    print('本机控制面板：' + link)
    if human_server:
        print(f'人工验证专用接口：127.0.0.1:{human_server.server_port} → {human_server.origin}')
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
        dashboard_link_file.unlink(missing_ok=True)
        if human_server:
            human_server.shutdown()
            human_thread.join(timeout=5)
            human_server.server_close()
        if service.worker_active and service.engine:
            service.engine.control.stop.set()
            service.engine.control.pause.clear()
            service.worker.join(timeout=60)
        server.server_close()
        stopped = service.close()
        if not service.running() and stopped:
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
