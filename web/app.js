'use strict';
const $ = id => document.getElementById(id);
const publicDashboard = location.protocol === 'https:';
if (location.hash) history.replaceState(null, '', location.pathname + location.search);
let state = {rows: [], events: [], running: false, paused: false}, selected = new Set(), page = 1;
let toastTimer, polling = false, logSignature = '', tableSignature = '', stopped = false;
let linkSession = null, linkPage = 1, linkBusy = false;
const PAGE_SIZE = 200;

function toast(message) {
  $('toast').textContent = message;
  $('toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, 6500);
}

async function api(path, payload, raw = false) {
  const options = {headers: {}, credentials:'same-origin', cache: 'no-store'};
  if (payload !== undefined) {
    options.method = 'POST'; options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(payload);
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    let message = '请求未完成，请检查本地工具是否仍在运行。';
    try { message = (await response.json()).error || message; } catch (_) {}
    const error = new Error(message); error.status = response.status; throw error;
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
  if (['未检查','无邮件'].includes(label)) return 'phase-unknown';
  return 'phase-pending';
}

function filteredRows() {
  const search = $('search').value.toLowerCase(), filter = $('filter').value;
  const columns = [...document.querySelectorAll('.column-filter')]
    .filter(select => select.value).map(select => [select.dataset.column, select.value]);
  return state.rows.filter(r => {
    const matches = filter === 'all'
      || (filter === 'register' && !r.submitted_at && !['confirmed','existing'].includes(r.registration_status)
          && !['blocked','unusable'].includes(r.mail_status))
      || (filter === 'activation' && ['confirmed','existing'].includes(r.registration_status)
          && !['activated','verified'].includes(r.activation_status))
      || (filter === 'vote' && r.followup_status === 'todo');
    return matches && columns.every(([column, value]) => String(r[column]) === value)
      && (r.email.toLowerCase().includes(search) || String(r.number).includes(search));
  });
}

function renderTable() {
  const rows = filteredRows(), pages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
  page = Math.min(page, pages);
  const visible = rows.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);
  const fragment = document.createDocumentFragment();
  for (const r of visible) {
    const tr = node('tr'), checkCell = node('td'), check = node('input');
    check.type = 'checkbox'; check.checked = selected.has(r.email);
    check.setAttribute('aria-label', `选择 ${r.email}`);
    check.addEventListener('change', () => { check.checked ? selected.add(r.email) : selected.delete(r.email); selectionSummary(); });
    checkCell.append(check);
    const numberCell = node('td', 'number-cell', String(r.number));
    const emailCell = node('td'), emailLine = node('div','email-line');
    const openMail = node('button','open-mail','查看邮件');
    openMail.type = 'button'; openMail.dataset.loaded = String(r.credential_loaded);
    openMail.disabled = publicDashboard || !r.credential_loaded || state.demo || state.running || state.importing || state.mail_opening;
    openMail.title = r.credential_loaded ? '在邮箱工具打开此账号的收件箱' : '请先导入此邮箱的四字段凭据';
    openMail.addEventListener('click', async () => {
      openMail.disabled = true;
      try { await api('/api/open-mail', {email:r.email}); toast('已打开对应邮箱的收件箱。'); await poll(); }
      catch (error) { toast(error.message); }
      finally { openMail.disabled = publicDashboard || state.demo || state.running || state.importing || state.mail_opening || !r.credential_loaded; }
    });
    emailLine.append(node('div','email',r.email), openMail);
    emailCell.append(emailLine);
    if (r.status === 'human') {
      emailCell.append(node('span', 'human-status', '待人机验证'));
      const humanLink = node('a', 'manual-link', '进入验证');
      humanLink.href = `/human?email=${encodeURIComponent(r.email)}`;
      emailCell.append(humanLink);
    }
    emailCell.append(node('div','note',r.note || (r.credential_loaded ? '等待进入队列' : '请导入四字段邮箱凭据，才能检查收信')));
    const mailCell = node('td'); mailCell.append(node('span',`badge phase-${r.mail_status}`,r.mail_label));
    const registrationCell = node('td'); registrationCell.append(node('span',`badge ${stageTone(r.registration_label)}`,r.registration_label));
    const activationCell = node('td'); activationCell.append(node('span',`badge ${stageTone(r.activation_label)}`,r.activation_label));
    if (r.submitted_at && (r.registration_status === 'confirmed'
        || ['link_found','link_opened'].includes(r.activation_status))
        && !['activated','verified'].includes(r.activation_status)) {
      const confirmActivation = node('button','quiet manual-activation','确认已激活');
      confirmActivation.type = 'button';
      confirmActivation.addEventListener('click', async () => {
        if (!confirm(`请确认 ${r.email} 的激活页面已显示成功，或该账号已通过登录验证。`)) return;
        confirmActivation.disabled = true;
        try {
          await api('/api/action',{action:'confirm_activation',emails:[r.email],confirmed:true});
          toast('已记录手动激活。'); await poll();
        } catch (error) { toast(error.message); confirmActivation.disabled = false; }
      });
      activationCell.append(confirmActivation);
    }
    const loginCell = node('td'); loginCell.append(node('span',`badge ${stageTone(r.login_label)}`,r.login_label));
    const followupCell = node('td'); followupCell.append(node('span',`badge phase-${r.followup_status}`,r.followup_label));
    if (r.followup_note) followupCell.append(node('div','mini-note',r.followup_note));
    const followupActions = node('div','row-followup');
    const taskLink = node('button','quiet','打开投票');
    taskLink.type = 'button'; taskLink.disabled = true; taskLink.title = '投票链接尚未配置';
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
    completed.append(completedCheck, document.createTextNode('已投票'));
    followupActions.append(taskLink, completed); followupCell.append(followupActions);
    const loadedCell = node('td'); loadedCell.append(node('span',r.credential_loaded?'loaded':'unloaded',r.credential_loaded?'已保存':'待导入'));
    tr.append(checkCell, numberCell, emailCell, mailCell, registrationCell, activationCell, loginCell, followupCell, loadedCell); fragment.append(tr);
  }
  $('tasks').replaceChildren(fragment);
  $('empty').hidden = rows.length > 0;
  $('page-label').textContent = `${page} / ${pages}`;
  $('prev').disabled = page === 1; $('next').disabled = page === pages;
  selectionSummary();
}

function selectionSummary() {
  $('selected-count').textContent = `已选择 ${selected.size} 个`;
  const visible = filteredRows().slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);
  const count = visible.filter(r => selected.has(r.email)).length;
  $('select-page').checked = visible.length > 0 && count === visible.length;
  $('select-page').indeterminate = count > 0 && count < visible.length;
}

function render() {
  renderLiveQueue();
  $('password').value = state.tvb_password || '';
  $('demo-banner').hidden = !state.demo;
  $('count-total').textContent = state.rows.length;
  $('count-loaded').textContent = `${state.rows.filter(r=>r.credential_loaded).length} 个已保存凭据`;
  $('count-mail').textContent = state.rows.filter(r=>r.mail_status==='usable').length;
  $('count-registered').textContent = state.rows.filter(r=>['confirmed','existing'].includes(r.registration_status)).length;
  $('count-success').textContent = state.rows.filter(r=>['activated','verified'].includes(r.activation_status)).length;
  $('count-login').textContent = state.rows.filter(r=>r.login_status === 'success').length;
  $('run-status').textContent = state.mail_opening ? '正在打开对应邮箱的收件箱' : state.importing ? '正在读取提货链接并保存邮箱' : state.running ? (state.paused ? '已暂停 · 点击继续恢复' : `${state.current_activity || '队列准备中'}${state.current ? ' · ' + state.current : ''}`) : `${state.background_paused ? '后台队列已暂停' : '就绪'} · 后台待执行 ${state.background_jobs?.queued || 0} 项 · 需核对 ${state.background_jobs?.review || 0} 项`;
  for (const id of ['start','activate','import','import-link','delivery-link','file','accounts','timeout','authorized','clear']) $(id).disabled = state.running || state.importing || state.mail_opening;
  $('rebuild-activation').hidden = !state.rebuild_activation_supported;
  $('rebuild-activation').disabled = !state.background_paused || state.running || state.importing || state.mail_opening;
  renderLinkPages();
  for (const button of document.querySelectorAll('.column-check')) button.disabled = state.running || state.importing || state.mail_opening;
  for (const button of document.querySelectorAll('.open-mail')) button.disabled = publicDashboard || state.demo || state.running || state.importing || state.mail_opening || button.dataset.loaded !== 'true';
  const members = state.members || [];
  $('member-summary').textContent = `成员 ${members.length} 人 · 已完成注册 ${members.reduce((sum, item) => sum + item.completed, 0)} 个`;
  $('member-list').replaceChildren(...members.map(item => {
    const line = node('div', 'member-row');
    line.append(node('strong', '', item.name), node('span', '', `已完成 ${item.completed} 个${item.active_email ? ' · 领取 #' + item.active_number + ' ' + item.active_email : ''}`));
    return line;
  }));
  $('pause').disabled = !state.running; $('stop').disabled = !state.running;
  $('pause').textContent = state.paused ? '继续' : '暂停';
  $('background-pause').textContent = state.background_paused ? '继续后台队列' : '暂停后台队列';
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
    state = await api('/api/state');
    $('connection').textContent = publicDashboard ? '公网管理面板' : '仅本机可访问'; render();
  } catch (error) {
    $('connection').textContent = '连接中断';
  }
  finally { polling = false; }
}

function renderLiveQueue() {
  const queue = state.queue || {running:[], waiting:[], running_count:0, waiting_count:0, recent_login:[]};
  const labels = {intake:'检查邮箱并入池', mail:'检查邮箱', registration:'检查注册', activation:'检查激活',
    login:'检查登录', register:'检查邮箱并入池', new:'注册', check:'检查', human:'人机验证'};
  for (const [status, target] of [['running','queue-running'], ['waiting','queue-waiting']]) {
    const items = queue[status] || [], count = queue[status+'_count'] || 0;
    $(target+'-count').textContent = count;
    if (!items.length) {
      $(target).replaceChildren(node('p','help',status==='running' ? '当前没有执行中的任务。' : '当前没有等待任务。'));
      continue;
    }
    const fragment = document.createDocumentFragment();
    for (const item of items) {
      const line = node('div','live-queue-item');
      let action = labels[item.kind] || item.kind;
      if (item.mode === 'manual') action = `成员 ${item.owner} 已领取注册`;
      else if (item.mode === 'browser') action = '浏览器已领取验证';
      else if (status === 'running' && item.detail) action = item.detail;
      else if (status === 'waiting') {
        const seconds = Math.max(0, Math.ceil(Number(item.run_after) - Date.now() / 1000));
        const delay = seconds >= 60 ? `${Math.ceil(seconds / 60)} 分钟后复查` : `${seconds} 秒后复查`;
        const activationStep = {awaiting_email:'等待激活邮件',link_found:'等待点击激活链接',
          link_opened:'等待验证激活结果'}[item.activation_status];
        action = `${item.kind === 'activation' && activationStep ? activationStep : '等待'+action} · ${seconds ? delay : '即将执行'}`;
      }
      line.append(node('strong','queue-number',`#${item.number}`), node('div','queue-details',action),
        node('span','queue-email',item.email));
      fragment.append(line);
    }
    if (count > items.length) fragment.append(node('p','help',
      `另有 ${count-items.length} 项${status==='running' ? '正在执行' : '正在等待'}，任务表可按编号查看。`));
    $(target).replaceChildren(fragment);
  }
  const recent = queue.recent_login || [];
  $('queue-login-count').textContent = recent.length;
  if (!recent.length) {
    $('queue-login').replaceChildren(node('p','help','暂无已结束的登录检查。'));
  } else {
    const fragment = document.createDocumentFragment();
    for (const item of recent) {
      const line = node('div','live-queue-item');
      const outcome = item.login_status === 'success' ? '登录正常' : '结果待人工核对';
      const time = new Date(item.finished_at * 1000).toLocaleTimeString('zh-CN', {hour:'2-digit',minute:'2-digit'});
      line.append(node('strong','queue-number',`#${item.number}`),
        node('div','queue-details',`${time} · ${outcome} · ${item.note || '检查已结束'}`),
        node('span','queue-email',item.email));
      fragment.append(line);
    }
    $('queue-login').replaceChildren(fragment);
  }
}

async function pollQueue() {
  if (stopped) return;
  try { state.queue = (await api('/api/queue')).queue; renderLiveQueue(); }
  catch (_) {}
}

async function chooseFile(file) {
  if (!file || state.running || state.importing || state.mail_opening) return;
  if (file.size > 25_000_000) return toast('文件过大，最多 25 MB。');
  $('accounts').value = await file.text(); $('file-name').textContent = file.name;
  $('import-result').textContent = '文件已读取，请点击“导入队列”。';
}
$('file').addEventListener('change', e => chooseFile(e.target.files[0]));
$('drop-zone').addEventListener('dragover', e => {e.preventDefault(); if(!state.running) $('drop-zone').classList.add('drag');});
$('drop-zone').addEventListener('dragleave', () => $('drop-zone').classList.remove('drag'));
$('drop-zone').addEventListener('drop', e => { e.preventDefault(); $('drop-zone').classList.remove('drag'); chooseFile(e.dataTransfer.files[0]); });
function importChunks(text) {
  const encoder = new TextEncoder(), seen = new Set(), lines = [];
  let duplicates = 0, bytes = 0;
  for (const [index, raw] of text.replace(/^\uFEFF/, '').split(/\r?\n/).entries()) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    const parts = line.split(line.includes('----') ? '----' : '\t').map(part => part.trim());
    if (parts.length !== 4 || parts.some(part => !part))
      throw new Error(`第 ${index+1} 行需要完整的四个字段。`);
    const email = parts[0].toLowerCase();
    if (seen.has(email)) { duplicates++; continue; }
    seen.add(email);
    lines.push(line);
    bytes += encoder.encode(line).length + 1;
    if (lines.length > 10000) throw new Error('单次最多导入 10,000 个邮箱。');
    if (bytes > 25_000_000) throw new Error('导入文本过大，单次最多 25 MB。');
  }
  if (!lines.length) throw new Error('没有可导入的邮箱。');
  const chunks = [], current = [];
  let currentBytes = 0;
  for (const line of lines) {
    const size = encoder.encode(line).length + 1;
    if (size > 700_000) throw new Error('单行邮箱资料过大。');
    if (current.length && (current.length >= 500 || currentBytes + size > 700_000)) {
      chunks.push(current.join('\n')); current.length = 0; currentBytes = 0;
    }
    current.push(line); currentBytes += size;
  }
  if (current.length) chunks.push(current.join('\n'));
  return {chunks, duplicates, loaded:lines.length};
}
$('import').addEventListener('click', async () => {
  $('import').disabled = true;
  let saved = 0;
  try {
    const batch = importChunks($('accounts').value);
    let added = 0, duplicates = batch.duplicates;
    for (const [index, chunk] of batch.chunks.entries()) {
      const result = await api('/api/import', {text:chunk});
      saved += result.loaded; added += result.added; duplicates += result.duplicates;
      $('import-result').textContent = `正在导入 ${index+1} / ${batch.chunks.length} 批，已保存 ${saved} 个邮箱。`;
    }
    $('accounts').value = ''; $('file').value = ''; $('file-name').textContent = '凭据已保存，输入框已清空';
    $('import-result').textContent = `已保存 ${batch.loaded} 个邮箱，新增 ${added} 个任务，忽略 ${duplicates} 个重复项。`;
    page = 1; await poll();
  } catch (error) {
    $('import-result').textContent = saved ? `已保存 ${saved} 个邮箱，可重试导入剩余内容。` : '';
    toast(error.message);
  }
  finally { $('import').disabled = state.running || state.importing || state.mail_opening; }
});
function renderLinkPages() {
  const busy = linkBusy || state.running || state.importing || state.mail_opening;
  $('link-pages').hidden = !linkSession;
  $('import-link').disabled = busy;
  $('link-page-size').disabled = busy;
  if (!linkSession) return;
  const {total, pages, page_size: size, imported} = linkSession;
  const start = (linkPage - 1) * size + 1, end = Math.min(total, linkPage * size);
  const saved = [...imported].reduce((sum, number) => sum + Math.min(size, total - (number - 1) * size), 0);
  $('link-page-label').textContent = `第 ${linkPage} / ${pages} 页`;
  $('link-page-range').textContent = `源记录 ${start}–${end}`;
  $('link-prev').disabled = busy || linkPage === 1;
  $('link-next').disabled = busy || linkPage === pages;
  $('link-import-page').disabled = busy || imported.has(linkPage);
  $('link-import-page').textContent = imported.has(linkPage) ? '本页已导入' : '导入本页';
  $('link-import-all').disabled = busy || imported.size === pages;
  $('link-progress').max = total;
  $('link-progress').value = saved;
  $('link-progress-label').textContent = `已保存 ${saved} / ${total} 个邮箱 · ${imported.size} / ${pages} 页`;
}

async function saveLinkPage(number) {
  const result = await api('/api/import-link/page', {token:linkSession.token, page:number});
  linkSession.imported = new Set(result.imported_pages);
  if (!result.already_imported) linkSession.added += result.added;
  renderLinkPages();
  return result;
}

$('import-link').addEventListener('click', async () => {
  const url = $('delivery-link').value.trim();
  if (!url) return toast('请先粘贴提货链接。');
  linkBusy = true; renderLinkPages();
  $('import-result').textContent = '正在读取提货页，请稍候……';
  try {
    const result = await api('/api/import-link/prepare', {url, page_size:Number($('link-page-size').value)});
    linkSession = {...result, imported:new Set(result.imported_pages), added:0};
    linkPage = 1;
    $('import-result').textContent = `读取完成：${result.total} 个邮箱，共 ${result.pages} 页；源数据重复 ${result.duplicates} 行。请选择导入本页或全部。`;
  } catch (error) { toast(error.message); }
  finally { linkBusy = false; await poll(); renderLinkPages(); }
});
$('link-prev').addEventListener('click', () => {linkPage--; renderLinkPages();});
$('link-next').addEventListener('click', () => {linkPage++; renderLinkPages();});
$('link-import-page').addEventListener('click', async () => {
  if (!linkSession || linkBusy) return;
  linkBusy = true; renderLinkPages();
  try {
    const result = await saveLinkPage(linkPage);
    $('import-result').textContent = `第 ${linkPage} 页已保存 ${result.loaded} 个邮箱，新增 ${result.added} 个任务。`;
    page = 1; await poll();
  } catch (error) { toast(error.message); }
  finally { linkBusy = false; renderLinkPages(); }
});
$('link-import-all').addEventListener('click', async () => {
  if (!linkSession || linkBusy) return;
  linkBusy = true; renderLinkPages();
  try {
    for (let number = 1; number <= linkSession.pages; number++) {
      if (linkSession.imported.has(number)) continue;
      await saveLinkPage(number);
      $('import-result').textContent = `正在导入第 ${number} / ${linkSession.pages} 页，已保存 ${linkSession.imported.size} 页，新增 ${linkSession.added} 个任务。`;
    }
    $('delivery-link').value = '';
    $('import-result').textContent = `已完成 ${linkSession.pages} 页，共 ${linkSession.total} 个邮箱，新增 ${linkSession.added} 个任务。`;
    page = 1; await poll();
  } catch (error) { toast(error.message); }
  finally { linkBusy = false; renderLinkPages(); }
});

async function start(mode) {
  if (!$('authorized').checked) return toast('请先确认邮箱授权、成年及本批次 TVB 服务条款。');
  if (mode === 'activation' && !confirm('只继续已提交账号的收信和激活，不会重新注册。确定继续？')) return;
  try {
    const result = await api('/api/start', {authorized: true, mode,
      timeout: Number($('timeout').value), emails: [...selected]});
    toast(`已开始 ${result.count} 个账号的${mode === 'new' ? '邮箱检查与入池' : '激活检查'}。`); await poll();
  } catch (error) { toast(error.message); }
}
$('start').addEventListener('click', () => start('new'));
$('activate').addEventListener('click', () => start('activation'));
$('rebuild-activation').addEventListener('click', async () => {
  try {
    const result = await api('/api/action', {action:'rebuild_activation_queue'});
    toast(`已重排 ${result.activation} 个待激活任务，穿插 ${result.login} 个登录检查。`);
    await poll();
  } catch (error) { toast(error.message); }
});
async function checkStage(stage) {
  if (!selected.size) return toast('请先勾选要检查的邮箱。');
  try {
    const result = await api('/api/check', {stage, emails:[...selected]});
    const skipped = result.skipped ? `，跳过 ${result.skipped} 个前置步骤未完成的账号` : '';
    const confirmed = result.already_confirmed ? `，已按保存状态确认 ${result.already_confirmed} 个已激活账号` : '';
    toast(!result.count
      ? result.already_confirmed
        ? `已按保存状态确认 ${result.already_confirmed} 个账号已激活${skipped}。`
        : `未加入检查队列；已跳过 ${result.skipped} 个前置步骤未完成的账号。`
      : stage === 'login'
        ? `已将 ${result.count} 个登录检查加入运行队列${skipped}；检查窗口会在运行后台的 Mac 上弹出。`
        : `已将 ${result.count} 个账号加入检查队列${confirmed}${skipped}；运行步骤会显示在运行队列。`);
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
$('background-pause').addEventListener('click', () => action(state.background_paused ? 'resume_background' : 'pause_background'));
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
$('save-operator').addEventListener('click', async () => {
  const name=$('operator-name-admin').value.trim(), password=$('operator-password-admin').value;
  try {
    await api('/api/operators',{name,password});
    $('operator-password-admin').value='';
    $('operator-result').textContent=`已保存 LKS 董事会成员 ${name}。请将登录资料单独告知本人。`;
    await poll();
  } catch(error) { toast(error.message); }
});
$('search').addEventListener('input', () => {page=1;renderTable();});
$('filter').addEventListener('change', () => {page=1;renderTable();});
for (const select of document.querySelectorAll('.column-filter')) {
  select.addEventListener('change', () => {page=1;renderTable();});
}
$('select-page').addEventListener('change', () => {
  for (const r of filteredRows().slice((page-1)*PAGE_SIZE,page*PAGE_SIZE)) $('select-page').checked ? selected.add(r.email) : selected.delete(r.email);
  renderTable();
});
async function setFollowup(status) {
  if (!selected.size) return toast('请先选择已激活的账号。');
  const label = {todo:'待投票',done:'已投票',skipped:'跳过投票'}[status];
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
if (publicDashboard) $('exit').hidden = true;
poll(); setInterval(poll, 10000); setInterval(pollQueue, 2000);
