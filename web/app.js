'use strict';
const $ = id => document.getElementById(id);
const fragment = location.hash.slice(1);
if (fragment) sessionStorage.setItem('tvb-local-session', fragment);
const token = fragment || sessionStorage.getItem('tvb-local-session') || '';
history.replaceState(null, '', location.pathname);
let state = {rows: [], events: [], running: false, paused: false}, selected = new Set(), page = 1;
let toastTimer, polling = false, logSignature = '', tableSignature = '', stopped = false;

function toast(message) {
  $('toast').textContent = message;
  $('toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, 6500);
}

async function api(path, payload, raw = false) {
  const options = {headers: {'X-App-Token': token}, cache: 'no-store'};
  if (payload !== undefined) {
    options.method = 'POST'; options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(payload);
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    let message = '请求未完成，请检查本地工具是否仍在运行。';
    try { message = (await response.json()).error || message; } catch (_) {}
    throw new Error(message);
  }
  return raw ? response : response.json();
}

function node(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}

function stageTone(label) {
  if (['已注册','已激活','登录正常'].includes(label)) return 'phase-success';
  if (label === '未检查') return 'phase-unknown';
  return 'phase-pending';
}

function filteredRows() {
  const search = $('search').value.toLowerCase(), filter = $('filter').value;
  return state.rows.filter(r => {
    let matches = filter === 'all' || filter === r.status;
    if (filter === 'mail:usable') matches = r.mail_status === 'usable';
    if (filter === 'mail:unusable') matches = ['unusable','blocked','error'].includes(r.mail_status);
    if (filter === 'registration:submitted') matches = ['confirmed','existing'].includes(r.registration_status);
    if (filter === 'activation:awaiting_email') matches = ['awaiting_email','link_opened'].includes(r.activation_status);
    if (filter === 'activation:verified') matches = ['activated','verified'].includes(r.activation_status);
    if (filter === 'login:success') matches = r.login_status === 'success';
    if (filter === 'followup:todo') matches = r.followup_status === 'todo';
    if (filter === 'human') matches = r.status === 'human';
    if (filter === 'attention') matches = ['human','review','failed','existing','awaiting_email'].includes(r.status);
    if (filter === 'unloaded') matches = !r.credential_loaded;
    return r.email.toLowerCase().includes(search) && matches;
  });
}

function renderTable() {
  const rows = filteredRows(), pages = Math.max(1, Math.ceil(rows.length / 100));
  page = Math.min(page, pages);
  const visible = rows.slice((page - 1) * 100, page * 100);
  const fragment = document.createDocumentFragment();
  for (const r of visible) {
    const tr = node('tr'), checkCell = node('td'), check = node('input');
    check.type = 'checkbox'; check.checked = selected.has(r.email);
    check.setAttribute('aria-label', `选择 ${r.email}`);
    check.addEventListener('change', () => { check.checked ? selected.add(r.email) : selected.delete(r.email); selectionSummary(); });
    checkCell.append(check);
    const emailCell = node('td'), emailLine = node('div','email-line');
    const openMail = node('button','open-mail','查看邮件');
    openMail.type = 'button'; openMail.dataset.loaded = String(r.credential_loaded);
    openMail.disabled = !r.credential_loaded || state.demo || state.running || state.importing || state.mail_opening;
    openMail.title = r.credential_loaded ? '在邮箱工具打开此账号的收件箱' : '请先导入此邮箱的四字段凭据';
    openMail.addEventListener('click', async () => {
      openMail.disabled = true;
      try { await api('/api/open-mail', {email:r.email}); toast('已打开对应邮箱的收件箱。'); await poll(); }
      catch (error) { toast(error.message); }
      finally { openMail.disabled = state.demo || state.running || state.importing || state.mail_opening || !r.credential_loaded; }
    });
    emailLine.append(node('div','email',r.email), openMail);
    if (r.status === 'human' && !r.submitted_at) {
      const activeHuman = state.running && state.operation === 'human' && state.current === r.email;
      const humanLink = node('button', 'manual-link', activeHuman ? '验证进行中' : r.manual_queued ? '已排队' : '完成人机验证 ↗');
      humanLink.type = 'button';
      humanLink.disabled = r.manual_queued || activeHuman || state.importing || state.mail_opening;
      humanLink.addEventListener('click', async () => {
        humanLink.disabled = true;
        try {
          const result = await api('/api/resume-human', {email:r.email});
          toast(result.queued ? '已加入串行队列，当前任务结束后打开注册页。' : '正在打开此账号的注册页，请完成人机验证。');
          await poll();
        } catch (error) { toast(error.message); humanLink.disabled = false; }
      });
      emailLine.append(humanLink);
    }
    emailCell.append(emailLine);
    if (r.status === 'human') emailCell.append(node('span', 'human-status', '待人机验证'));
    emailCell.append(node('div','note',r.note || (r.credential_loaded ? '等待进入队列' : '请导入四字段邮箱凭据，才能检查收信')));
    const mailCell = node('td'); mailCell.append(node('span',`badge phase-${r.mail_status}`,r.mail_label));
    const registrationCell = node('td'); registrationCell.append(node('span',`badge ${stageTone(r.registration_label)}`,r.registration_label));
    const activationCell = node('td'); activationCell.append(node('span',`badge ${stageTone(r.activation_label)}`,r.activation_label));
    const loginCell = node('td'); loginCell.append(node('span',`badge ${stageTone(r.login_label)}`,r.login_label));
    const followupCell = node('td'); followupCell.append(node('span',`badge phase-${r.followup_status}`,r.followup_label));
    if (r.followup_note) followupCell.append(node('div','mini-note',r.followup_note));
    const followupActions = node('div','row-followup');
    const taskLink = node('button','quiet','打开任务');
    taskLink.type = 'button'; taskLink.disabled = true; taskLink.title = '任务链接尚未配置';
    const completed = node('label');
    const completedCheck = node('input'); completedCheck.type = 'checkbox';
    completedCheck.checked = r.followup_status === 'done';
    completedCheck.disabled = state.running || state.mail_opening || !['activated','verified'].includes(r.activation_status);
    completedCheck.addEventListener('change', async () => {
      const next = completedCheck.checked ? 'done' : 'todo';
      completedCheck.disabled = true;
      try { await api('/api/action', {action:'set_followup', status:next, emails:[r.email]}); await poll(); }
      catch (error) { completedCheck.checked = !completedCheck.checked; toast(error.message); }
      finally { completedCheck.disabled = false; }
    });
    completed.append(completedCheck, document.createTextNode('人工完成'));
    followupActions.append(taskLink, completed); followupCell.append(followupActions);
    const loadedCell = node('td'); loadedCell.append(node('span',r.credential_loaded?'loaded':'unloaded',r.credential_loaded?'已保存':'待导入'));
    tr.append(checkCell, emailCell, mailCell, registrationCell, activationCell, loginCell, followupCell, loadedCell); fragment.append(tr);
  }
  $('tasks').replaceChildren(fragment);
  $('empty').hidden = rows.length > 0;
  $('page-label').textContent = `${page} / ${pages}`;
  $('prev').disabled = page === 1; $('next').disabled = page === pages;
  selectionSummary();
}

function selectionSummary() {
  $('selected-count').textContent = `已选择 ${selected.size} 个`;
  const visible = filteredRows().slice((page - 1) * 100, page * 100);
  const count = visible.filter(r => selected.has(r.email)).length;
  $('select-page').checked = visible.length > 0 && count === visible.length;
  $('select-page').indeterminate = count > 0 && count < visible.length;
}

function render() {
  $('demo-banner').hidden = !state.demo;
  $('count-total').textContent = state.rows.length;
  $('count-loaded').textContent = `${state.rows.filter(r=>r.credential_loaded).length} 个已保存凭据`;
  $('count-mail').textContent = state.rows.filter(r=>r.mail_status==='usable').length;
  $('count-registered').textContent = state.rows.filter(r=>['confirmed','existing'].includes(r.registration_status)).length;
  $('count-success').textContent = state.rows.filter(r=>['activated','verified'].includes(r.activation_status)).length;
  $('run-status').textContent = state.mail_opening ? '正在打开对应邮箱的收件箱' : state.importing ? '正在读取提货链接并保存邮箱' : state.running ? (state.paused ? '已暂停 · 点击继续恢复' : `${state.current_activity || '队列准备中'}${state.current ? ' · ' + state.current : ''}`) : '就绪 · 可开始或继续队列';
  for (const id of ['start','activate','import','import-link','delivery-link','file','accounts','timeout','interval','authorized','clear']) $(id).disabled = state.running || state.importing || state.mail_opening;
  for (const button of document.querySelectorAll('.column-check')) button.disabled = state.running || state.importing || state.mail_opening;
  for (const button of document.querySelectorAll('.open-mail')) button.disabled = state.demo || state.running || state.importing || state.mail_opening || button.dataset.loaded !== 'true';
  $('pause').disabled = !state.running; $('stop').disabled = !state.running;
  $('pause').textContent = state.paused ? '继续' : '暂停';
  const current = state.rows.find(r=>r.email===state.current);
  const attention = state.running && state.operation !== 'check' && current && ['human','review'].includes(current.status);
  $('attention').hidden = !attention;
  if (attention) {
    const review = current.status === 'review';
    $('attention-title').textContent = review ? '需要核对激活结果' : '需要你完成人机验证';
    $('attention-text').textContent = current.email + ' · ' + current.note;
    $('confirm-success').hidden = !review;
    $('demo-continue').hidden = !state.demo || review;
    $('focus').hidden = !!state.demo;
  }
  const nextTableSignature = JSON.stringify(state.rows);
  if (tableSignature !== nextTableSignature) {
    tableSignature = nextTableSignature;
    renderTable();
  }
  const signature = JSON.stringify(state.events);
  if (signature !== logSignature) {
    logSignature = signature;
    const entries = document.createDocumentFragment();
    for (const e of state.events.slice(-30).reverse()) {
      const line = node('div','log-line');
      line.append(node('span','log-time',e.time.slice(11,19)), node('span','log-message',(e.email ? e.email + ' · ' : '') + e.message));
      entries.append(line);
    }
    if (state.events.length) $('logs').replaceChildren(entries);
  }
}

async function poll() {
  if (polling || stopped) return;
  polling = true;
  try {
    state = await api('/api/state'); $('connection').textContent = '仅本机可访问'; render();
  } catch (error) { $('connection').textContent = '连接中断'; }
  finally { polling = false; }
}

async function chooseFile(file) {
  if (!file || state.running || state.importing || state.mail_opening) return;
  if (file.size > 12_000_000) return toast('文件过大，最多 12 MB。');
  $('accounts').value = await file.text(); $('file-name').textContent = file.name;
  $('import-result').textContent = '文件已读取，请点击“导入队列”。';
}
$('file').addEventListener('change', e => chooseFile(e.target.files[0]));
$('drop-zone').addEventListener('dragover', e => {e.preventDefault(); if(!state.running) $('drop-zone').classList.add('drag');});
$('drop-zone').addEventListener('dragleave', () => $('drop-zone').classList.remove('drag'));
$('drop-zone').addEventListener('drop', e => { e.preventDefault(); $('drop-zone').classList.remove('drag'); chooseFile(e.dataTransfer.files[0]); });
$('import').addEventListener('click', async () => {
  $('import').disabled = true;
  try {
    const result = await api('/api/import', {text: $('accounts').value});
    $('accounts').value = ''; $('file').value = ''; $('file-name').textContent = '凭据已保存，输入框已清空';
    $('import-result').textContent = `已保存 ${result.loaded} 个邮箱，新增 ${result.added} 个任务，忽略 ${result.duplicates} 个重复项。`;
    page = 1; await poll();
  } catch (error) { toast(error.message); }
  finally { $('import').disabled = state.running || state.importing || state.mail_opening; }
});
$('import-link').addEventListener('click', async () => {
  const url = $('delivery-link').value.trim();
  if (!url) return toast('请先粘贴提货链接。');
  $('import-link').disabled = true;
  $('import-result').textContent = '正在读取链接中的全部邮箱，请稍候……';
  try {
    const result = await api('/api/import-link', {url});
    $('delivery-link').value = '';
    $('import-result').textContent = `已从链接保存 ${result.loaded} 个邮箱，新增 ${result.added} 个任务，忽略 ${result.duplicates} 个重复项。`;
    page = 1; await poll();
  } catch (error) { $('import-result').textContent = ''; toast(error.message); }
  finally { $('import-link').disabled = state.running || state.importing || state.mail_opening; }
});

async function start(mode) {
  if (!$('authorized').checked) return toast('请先确认邮箱授权、成年及本批次 TVB 服务条款。');
  if (mode === 'activation' && !confirm('只继续已提交账号的收信和激活，不会重新注册。确定继续？')) return;
  try {
    const result = await api('/api/start', {authorized: true, mode,
      timeout: Number($('timeout').value), interval: Number($('interval').value), emails: [...selected]});
    toast(`已开始 ${result.count} 个任务。`); await poll();
  } catch (error) { toast(error.message); }
}
$('start').addEventListener('click', () => start('new'));
$('activate').addEventListener('click', () => start('activation'));
async function checkStage(stage) {
  if (!selected.size) return toast('请先勾选要检查的邮箱。');
  try {
    const result = await api('/api/check', {stage, emails:[...selected]});
    toast(`已开始检查 ${result.count} 个账号；控制面板和任务页面在同一窗口切换。`);
    await poll();
  } catch (error) { toast(error.message); }
}
for (const button of document.querySelectorAll('.column-check')) {
  button.addEventListener('click', () => checkStage(button.dataset.stage));
}
async function action(name, extra = {}) {
  try { await api('/api/action', {action: name, ...extra}); await poll(); }
  catch (error) { toast(error.message); }
}
$('pause').addEventListener('click', () => action(state.paused?'resume':'pause'));
$('stop').addEventListener('click', () => action('stop'));
$('skip').addEventListener('click', () => action('skip'));
$('focus').addEventListener('click', () => action('focus'));
$('demo-continue').addEventListener('click', () => action('demo_continue'));
$('confirm-success').addEventListener('click', () => {
  if (confirm('请确认当前邮箱已激活。这个结果将标记为“用户确认”。')) action('confirm_success',{confirmed:true});
});
$('copy-password').addEventListener('click', async () => {
  try { await navigator.clipboard.writeText($('password').value); toast('统一 TVB 密码已复制。'); }
  catch (_) { $('password').select(); toast('请按 ⌘C 复制已选中的密码。'); }
});
$('clear').addEventListener('click', () => {
  if (confirm('永久删除本机保存的邮箱密码、Client ID 和刷新令牌？任务进度会保留，之后需要重新导入凭据。')) action('clear_credentials');
});
$('search').addEventListener('input', () => {page=1;renderTable();});
$('filter').addEventListener('change', () => {page=1;renderTable();});
$('select-page').addEventListener('change', () => {
  for (const r of filteredRows().slice((page-1)*100,page*100)) $('select-page').checked ? selected.add(r.email) : selected.delete(r.email);
  renderTable();
});
async function setFollowup(status) {
  if (!selected.size) return toast('请先选择已激活的账号。');
  const label = {todo:'后续待办',done:'人工已完成',skipped:'跳过后续任务'}[status];
  const note = prompt(`为 ${selected.size} 个账号设置“${label}”。可填写通用备注：`, '');
  if (note === null) return;
  try {
    const result = await api('/api/action',{action:'set_followup',status,note,emails:[...selected]});
    toast(`已更新 ${result.count} 个账号。`); await poll();
  } catch (error) {toast(error.message);}
}
$('followup-todo').addEventListener('click',()=>setFollowup('todo'));
$('followup-done').addEventListener('click',()=>setFollowup('done'));
$('followup-skip').addEventListener('click',()=>setFollowup('skipped'));
$('prev').addEventListener('click', () => {page--;renderTable();});
$('next').addEventListener('click', () => {page++;renderTable();});
$('export').addEventListener('click', async () => {
  try {
    const response = await api('/api/export', undefined, true), url = URL.createObjectURL(await response.blob());
    const a = node('a'); a.href=url; a.download='tvb-results.csv'; a.click(); setTimeout(()=>URL.revokeObjectURL(url),1000);
  } catch (error) {toast(error.message);}
});
$('exit').addEventListener('click', async () => {
  if (!confirm('退出工具会停止正在运行的任务。进度和已保存的邮箱凭据会保留。')) return;
  try {await api('/api/shutdown',{});stopped=true;$('connection').textContent='已退出';toast('工具已退出，可以关闭页面。');}
  catch (error) {toast(error.message);}
});
if (!token) toast('缺少本地会话，请通过 start.command 打开的页面进入。');
poll(); setInterval(poll, 1000);
