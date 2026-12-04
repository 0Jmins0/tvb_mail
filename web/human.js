'use strict';
const $ = id => document.getElementById(id);
const sessionId = location.pathname.startsWith('/human/session/') ? location.pathname.split('/').pop() : null;
let owner = null, claim = null, tasks = [], listAvailable = true, frameUrl = null, frameBusy = false, inputChain = Promise.resolve(), serverOffset = 0;

function setClaim(value) {
  claim=value;
  if (claim?.server_now) serverOffset=claim.server_now-Date.now()/1000;
}

async function request(path, payload) {
  const options = {credentials:'same-origin',cache:'no-store'};
  if (payload !== undefined) {
    options.method='POST'; options.headers={'Content-Type':'application/json'};
    options.body=JSON.stringify(payload);
  }
  for (let attempt=0; attempt<3; attempt++) {
    const response=await fetch(path,options);
    if (response.status===502 && /^DNS_HOSTNAME_/.test(response.headers.get('x-vercel-error') || '') && attempt<2) {
      await new Promise(resolve=>setTimeout(resolve,400*(attempt+1)));
      continue;
    }
    if (!response.ok) {
      let message='请求失败，请重试。';
      try { message=(await response.json()).error || message; } catch (_) {}
      const error=new Error(message); error.status=response.status; throw error;
    }
    return response.json();
  }
}

function showError(message) {
  const node=sessionId ? $('viewer-error') : $('error');
  node.textContent=message; node.hidden=false;
}

function countdown(deadline) {
  const seconds=Math.max(0,Math.ceil(deadline-Date.now()/1000-serverOffset));
  return `剩余 ${Math.floor(seconds/60)}:${String(seconds%60).padStart(2,'0')}`;
}

async function claimSelected(email, button) {
  if (button) button.disabled=true;
  try {
    const result=await request('/api/human/claim',email ? {email} : {});
    setClaim(result.claim);
    if (claim) location.href=`/human/session/${encodeURIComponent(claim.claim_id)}`;
  } catch (error) { showError(error.message); if (button) button.disabled=false; await refreshList(); }
}

async function claimLinkedAccount() {
  const email=new URLSearchParams(location.search).get('email');
  if (!email || !owner) return;
  history.replaceState(null,'','/human');
  if (claim) return;
  if (!listAvailable) {
    showError('当前服务正在运行旧版：可领取下一个待验证账号。队列结束并重启后可按指定邮箱进入。');
    return;
  }
  if (!tasks.some(item=>item.email.toLowerCase()===email.toLowerCase())) {
    showError('该账号当前不在待验证列表，可能已经被其他人领取或完成。');
    return;
  }
  await claimSelected(email);
}

function renderWork() {
  $('operator-label').textContent=`操作员：${owner}`;
  $('work-title').textContent=claim ? '正在验证' : '待验证列表';
  $('work-message').textContent=claim ? '请完成当前账号，或将它放回列表。' :
    listAvailable ? '点击一个账号进入验证页面；同一账号不会同时分配给两人。' :
      '当前服务仍在处理旧版队列，点击下方按钮领取一个待验证账号。';
  $('claim-card').hidden=!claim;
  $('task-list').hidden=!!claim;
  $('refresh').hidden=!!claim;
  if (claim) {
    $('claim-email').textContent=claim.email;
    $('deadline').textContent=countdown(claim.deadline);
    $('session-link').href=`/human/session/${encodeURIComponent(claim.claim_id)}`;
  }
  const list=$('task-list');
  list.replaceChildren();
  if (!listAvailable) {
    const button=document.createElement('button'); button.type='button';
    button.textContent='领取下一个待验证账号';
    button.addEventListener('click',()=>claimSelected(null,button));
    list.append(button);
  } else if (!tasks.length) {
    const empty=document.createElement('p'); empty.textContent='当前没有待验证账号。';
    list.append(empty);
  }
  for (const item of tasks) {
    const row=document.createElement('div'); row.className='task-item';
    const label=document.createElement('span'); label.textContent=item.email;
    const button=document.createElement('button'); button.type='button';
    button.textContent='进入验证';
    button.addEventListener('click',()=>claimSelected(item.email,button));
    row.append(label,button); list.append(row);
  }
}

async function refreshList() {
  setClaim((await request('/api/human/current')).claim);
  try {
    tasks=(await request('/api/human/list')).items || [];
    listAvailable=true;
  } catch(error) {
    if (error.status!==404) throw error;
    tasks=[]; listAvailable=false;
  }
  renderWork();
}

async function initPortal() {
  try {
    owner=(await request('/api/human/me')).name;
    $('work-panel').hidden=false;
    await refreshList();
    await claimLinkedAccount();
  } catch (error) {
    if (error.status===401) $('login-panel').hidden=false;
    else showError('服务暂不可用，Mac 服务或 Cloudflare Tunnel 尚未连接。请稍后刷新页面。');
  }
  $('login-form').addEventListener('submit', async e => {
    e.preventDefault();
    try {
      await request('/api/human/login',{name:$('operator-name').value.trim(),password:$('operator-password').value});
      $('operator-password').value=''; $('login-panel').hidden=true;
      owner=(await request('/api/human/me')).name;
      $('work-panel').hidden=false; await refreshList(); await claimLinkedAccount();
    } catch (error) { showError(error.message); }
  });
  $('refresh').addEventListener('click',async()=>{
    try { await refreshList(); } catch(error) { showError(error.message); }
  });
  $('release').addEventListener('click',async()=>{
    if (!claim) return;
    try { await request('/api/human/release',{claim_id:claim.claim_id}); setClaim(null); await refreshList(); }
    catch(error) { showError(error.message); }
  });
  $('logout').addEventListener('click',async()=>{
    await request('/api/human/logout',{}); location.href='/human';
  });
  setInterval(async()=>{
    if (!owner) return;
    try { await refreshList(); } catch (_) {}
  },5000);
}

async function sendInput(command) {
  inputChain=inputChain.then(()=>request('/api/human/input',{claim_id:sessionId,command}))
    .catch(error=>showError(error.message));
  return inputChain;
}

async function refreshFrame() {
  if (frameBusy || !sessionId || document.hidden) return;
  frameBusy=true;
  try {
    const response=await fetch(`/api/human/frame/${encodeURIComponent(sessionId)}`,{credentials:'same-origin',cache:'no-store'});
    if (response.status===200) {
      const url=URL.createObjectURL(await response.blob());
      $('screen').src=url;
      if (frameUrl) URL.revokeObjectURL(frameUrl);
      frameUrl=url;
    }
  } catch (_) {}
  finally { frameBusy=false; }
}

async function initViewer() {
  const screen=$('screen'); screen.tabIndex=0;
  const wrap=$('screen-wrap');
  const zoomSteps=[1,1.5,2,3];
  let zoomIndex=0, touchDrag=false, activePointer=null, touchStart=null, lastMove=0, pendingMove=null;
  const updateZoom=()=>{
    screen.style.width=`${Math.round(Math.min(wrap.clientWidth-2,1180)*zoomSteps[zoomIndex])}px`;
    $('zoom-label').textContent=`${zoomSteps[zoomIndex]*100}%`;
  };
  const changeZoom=delta=>{ zoomIndex=Math.max(0,Math.min(zoomSteps.length-1,zoomIndex+delta)); updateZoom(); };
  const coords=e=>{
    const rect=screen.getBoundingClientRect();
    return {x:Math.max(0,Math.min(1180,(e.clientX-rect.left)*1180/rect.width)),
            y:Math.max(0,Math.min(790,(e.clientY-rect.top)*790/rect.height))};
  };
  const move=e=>{
    pendingMove={type:'move',...coords(e)};
    if (performance.now()-lastMove>=90) {
      sendInput(pendingMove); pendingMove=null; lastMove=performance.now();
    }
  };
  screen.addEventListener('pointerdown',e=>{
    if (e.pointerType==='touch' && !touchDrag) {
      touchStart={id:e.pointerId,x:e.clientX,y:e.clientY};
      return;
    }
    if (e.pointerType==='mouse' && e.button!==0) return;
    e.preventDefault(); screen.focus(); screen.setPointerCapture(e.pointerId);
    activePointer=e.pointerId; pendingMove=null;
    sendInput({type:'down',...coords(e)});
  });
  screen.addEventListener('pointermove',e=>{
    if (e.pointerId===activePointer) move(e);
  });
  const releasePointer=e=>{
    if (e.pointerId===activePointer) {
      if (pendingMove) { sendInput(pendingMove); pendingMove=null; }
      sendInput({type:'up',...coords(e)});
      activePointer=null;
    } else if (touchStart?.id===e.pointerId) {
      if (Math.hypot(e.clientX-touchStart.x,e.clientY-touchStart.y)<15) sendInput({type:'click',...coords(e)});
      touchStart=null;
    }
  };
  screen.addEventListener('pointerup',releasePointer);
  screen.addEventListener('pointercancel',e=>{
    if (e.pointerId===activePointer) releasePointer(e);
    touchStart=null;
  });
  $('zoom-out').addEventListener('click',()=>changeZoom(-1));
  $('zoom-in').addEventListener('click',()=>changeZoom(1));
  $('view-toggle').addEventListener('click',()=>{
    const expanded=document.querySelector('.viewer').classList.toggle('expanded');
    $('view-toggle').textContent=expanded ? '退出全屏' : '全屏操作';
    document.body.style.overflow=expanded ? 'hidden' : '';
    requestAnimationFrame(updateZoom);
  });
  if (navigator.maxTouchPoints>0) $('touch-drag').hidden=false;
  $('touch-drag').addEventListener('click',()=>{
    touchDrag=!touchDrag;
    wrap.classList.toggle('touch-drag',touchDrag);
    $('touch-drag').classList.toggle('active',touchDrag);
    $('touch-drag').textContent=`触控拖动：${touchDrag ? '开' : '关'}`;
  });
  $('send-text').addEventListener('click',()=>{
    const input=$('remote-text'), value=input.value;
    if (!value) return;
    input.value=''; sendInput({type:'text',value});
  });
  window.addEventListener('resize',updateZoom);
  updateZoom();
  let timer=null, frameTimer=null;
  const stopPolling=()=>{
    if (timer) clearInterval(timer);
    if (frameTimer) clearInterval(frameTimer);
  };
  const poll=async()=>{
    try {
      const result=await request('/api/human/current');
      setClaim(result.claim);
      if (!claim || claim.claim_id!==sessionId) {
        $('viewer-status').textContent='认证已结束，请返回待验证列表。';
        $('screen-wrap').hidden=true;
        $('view-controls').hidden=true;
        $('viewer-hint').hidden=true;
        $('viewer-release').hidden=true;
        $('demo-complete').hidden=true;
        stopPolling();
        return false;
      }
      $('screen-wrap').hidden=false;
      $('view-controls').hidden=false;
      $('viewer-hint').hidden=false;
      $('viewer-email').textContent=claim.email;
      $('viewer-deadline').textContent=countdown(claim.deadline);
      $('viewer-status').textContent=claim.phase==='submitting' ? '正在提交注册，请勿重复操作。' :
        claim.session.state==='ready' ? '请完成画面中的人机验证。' : '正在准备认证页面……';
      if (claim.demo) $('demo-complete').hidden=false;
      if (!frameTimer) await refreshFrame();
    } catch (error) {
      if (error.status===401) {
        $('viewer-status').textContent='请先返回列表，在同一浏览器登录并领取账号。';
        $('screen-wrap').hidden=true;
        $('view-controls').hidden=true;
        $('viewer-hint').hidden=true;
        $('viewer-release').hidden=true;
        stopPolling();
        return false;
      }
      showError(error.message);
    }
  };
  screen.addEventListener('wheel',e=>{
    e.preventDefault();
    sendInput({type:'wheel',...coords(e),dx:e.deltaX,dy:e.deltaY});
  },{passive:false});
  screen.addEventListener('keydown',e=>{
    const allowed=['Backspace','Delete','Tab','Enter','Escape','ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Space'];
    if (allowed.includes(e.key)) { e.preventDefault(); sendInput({type:'key',value:e.key}); }
    else if (e.key.length===1) { e.preventDefault(); sendInput({type:'text',value:e.key}); }
  });
  $('viewer-release').addEventListener('click',async()=>{
    try { await request('/api/human/release',{claim_id:sessionId}); location.href='/human?manual=1'; }
    catch(error) { showError(error.message); }
  });
  $('demo-complete').addEventListener('click',async()=>{
    try { await request('/api/human/demo-complete',{claim_id:sessionId}); }
    catch(error) { showError(error.message); }
  });
  if (await poll()!==false) {
    timer=setInterval(poll,1000);
    frameTimer=setInterval(refreshFrame,350);
  }
}

if (sessionId) initViewer(); else initPortal();
