'use strict';
const $=id=>document.getElementById(id);
let operator=null, claim=null, serverOffset=0;

async function request(path, payload) {
  const options={credentials:'same-origin',cache:'no-store'};
  if (payload!==undefined) {
    options.method='POST'; options.headers={'Content-Type':'application/json'};
    options.body=JSON.stringify(payload);
  }
  for (let attempt=0;attempt<3;attempt++) {
    const response=await fetch(path,options);
    if (response.status===502 && /^DNS_HOSTNAME_/.test(response.headers.get('x-vercel-error')||'') && attempt<2) {
      await new Promise(resolve=>setTimeout(resolve,400*(attempt+1)));
      continue;
    }
    if (!response.ok) {
      let message='请求失败，请稍后重试。';
      try { message=(await response.json()).error||message; } catch (_) {}
      const error=new Error(message); error.status=response.status; throw error;
    }
    return response.json();
  }
}

function showError(message) { $('error').textContent=message; $('error').hidden=false; }
function clearError() { $('error').hidden=true; }
function showNotice(message) { $('notice').textContent=message; $('notice').hidden=false; }
async function updateStats() {
  if (!operator) return;
  const stats=await request('/api/human/manual/stats');
  $('member-stats').textContent=`我已完成 ${stats.completed} 个 · 待领取 ${stats.pending} 个`;
  $('member-stats').hidden=false;
}
function setClaim(value) {
  claim=value;
  if (value?.server_now) serverOffset=value.server_now-Date.now()/1000;
  render();
}
function updateDeadline() {
  if (!claim) return;
  const seconds=Math.max(0,Math.ceil(claim.deadline-Date.now()/1000-serverOffset));
  $('deadline').textContent=`当前账号保留时间：${Math.floor(seconds/60)}:${String(seconds%60).padStart(2,'0')}`;
}
function render() {
  $('login-panel').hidden=!!operator;
  $('work-panel').hidden=!operator;
  $('operator-label').hidden=!operator;
  if (!operator) return;
  $('operator-label').textContent=`LKS集团成员：${operator}`;
  $('task-card').hidden=!claim;
  $('empty-card').hidden=!!claim;
  if (claim) {
    $('task-number').textContent=`编号 #${claim.number}`;
    $('task-email').textContent=claim.email;
    $('task-password').textContent=claim.password;
    $('register-link').href=claim.register_url;
    updateDeadline();
  }
}

async function copyValue(value, button) {
  try {
    if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(value);
    else {
      const field=document.createElement('textarea');
      field.value=value; field.style.cssText='position:fixed;left:-9999px';
      document.body.append(field); field.select();
      if (!document.execCommand('copy')) throw new Error('复制失败');
      field.remove();
    }
    const label=button.textContent;
    button.textContent='已复制';
    setTimeout(()=>{button.textContent=label;},1500);
  } catch (_) { showError('复制失败，请长按文字手动复制。'); }
}

async function loadTask(autoClaim) {
  const current=(await request('/api/human/manual/current')).claim;
  setClaim(current);
  if (!current && autoClaim) setClaim((await request('/api/human/manual/claim',{})).claim);
  await updateStats().catch(()=>{});
}

async function init() {
  // The shared device may still have another member's cookie. Always start at login.
  render();
  try { await request('/api/human/logout',{}); } catch (_) {}
  $('login-form').addEventListener('submit',async e=>{
    e.preventDefault(); clearError();
    try {
      await request('/api/human/login',{
        name:$('operator-name').value.trim(),password:$('operator-password').value});
      $('operator-password').value='';
      operator=(await request('/api/human/me')).name;
      render(); await loadTask(true);
    } catch (error) { showError(error.message); }
  });
  $('copy-email').addEventListener('click',()=>{if (claim) copyValue(claim.email,$('copy-email'));});
  $('copy-password').addEventListener('click',()=>{if (claim) copyValue(claim.password,$('copy-password'));});
  $('complete-next').addEventListener('click',async()=>{
    if (!claim) return;
    const button=$('complete-next'), completed=claim.email;
    button.disabled=true; clearError();
    try {
      const result=await request('/api/human/manual/next',{claim_id:claim.claim_id});
      setClaim(result.claim);
      await updateStats().catch(()=>{});
      showNotice(`${completed} 已记录为完成注册申请，激活检查已排队。`);
      if (!result.claim) $('empty-message').textContent='当前没有更多待处理账号。';
    } catch (error) { showError(error.message); }
    finally { button.disabled=false; }
  });
  $('release').addEventListener('click',async()=>{
    if (!claim) return;
    const button=$('release'); button.disabled=true; clearError();
    try {
      await request('/api/human/manual/release',{claim_id:claim.claim_id});
      setClaim(null); $('empty-message').textContent='账号已放回队列。';
      await updateStats().catch(()=>{});
      showNotice('账号已放回队列，没有记录注册完成。');
    } catch (error) { showError(error.message); }
    finally { button.disabled=false; }
  });
  $('claim-next').addEventListener('click',async()=>{
    const button=$('claim-next'); button.disabled=true; clearError();
    try {
      setClaim((await request('/api/human/manual/claim',{})).claim);
      await updateStats().catch(()=>{});
      if (!claim) $('empty-message').textContent='当前没有待处理账号。';
    } catch (error) { showError(error.message); }
    finally { button.disabled=false; }
  });
  $('logout').addEventListener('click',async()=>{
    try { await request('/api/human/logout',{}); location.reload(); }
    catch (error) { showError(error.message); }
  });
  setInterval(updateDeadline,1000);
  setInterval(async()=>{
    if (!operator || !claim || document.hidden) return;
    try {
      const current=(await request('/api/human/manual/current')).claim;
      if (!current || current.claim_id!==claim.claim_id) {
        setClaim(current);
        $('empty-message').textContent='刚才的任务已结束或超时，请重新领取。';
      } else setClaim(current);
    } catch (_) {}
  },15000);
  setInterval(()=>updateStats().catch(()=>{}),15000);
}
init();
