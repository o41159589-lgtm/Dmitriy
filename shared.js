// TopLuck — shared helpers
// ── Auth + maintenance layer: wraps fetch() for all same-origin /api/ calls ──
// 1) attaches the signed Telegram initData (server verifies the HMAC -> real user id)
// 2) if the server answers 503 {maintenance:true} -> sends the player to maintenance.html
(function(){
  if(window.__tl_fetch_wrapped__) return;
  window.__tl_fetch_wrapped__ = true;
  const _fetch = window.fetch.bind(window);
  window.fetch = async function(input, init){
    let url = typeof input === 'string' ? input : (input && input.url) || '';
    const isApi = url.startsWith('/api/') || url.startsWith(location.origin + '/api/');
    if(!isApi) return _fetch(input, init);
    init = init ? {...init} : {};
    const h = new Headers(init.headers || (typeof input !== 'string' && input.headers) || {});
    const idata = window.Telegram?.WebApp?.initData;
    if(idata && !h.has('X-Tg-Init-Data')) h.set('X-Tg-Init-Data', idata);
    init.headers = h;
    const res = await _fetch(input, init);
    if(res.status === 503){
      try{
        const j = await res.clone().json();
        if(j && j.maintenance && !/maintenance\.html$/.test(location.pathname)){
          location.replace('maintenance.html' + (j.game ? '?game=' + encodeURIComponent(j.game) : ''));
        }
      }catch(_){}
    }
    return res;
  };
})();

// Redirects a banned user to banned.html with their ban reason.
// Call right after fetching /api/user/{uid} (or getting a 403 "banned" error from any action).
// Returns true if the user was redirected (caller should stop further execution).
function TL_guardBanned(user){
  if(user && user.banned){
    const reason = encodeURIComponent(user.ban_reason || '');
    location.replace('banned.html' + (reason ? ('?reason=' + reason) : ''));
    return true;
  }
  return false;
}

// Polls the server every `intervalMs` while the user is on a game/other page.
// If they get banned mid-session (even without doing anything), they're bounced
// to main.html first — which itself detects the ban and forwards to banned.html.
// This avoids duplicating the reason-lookup/redirect logic on every single page.
function TL_startBanPoll(uid, intervalMs){
  if(!uid) return;
  intervalMs = intervalMs || 8000;
  setInterval(async ()=>{
    try{
      const u = await fetch('/api/user/'+uid).then(r=>r.json());
      if(u && u.banned){ location.replace('main.html'); }
      const st = await fetch('/api/status').then(r=>r.json());
      const page = location.pathname.split('/').pop().replace('.html','');
      if(st && (st.maintenance || (st.disabled_games||[]).includes(page))){
        location.replace('maintenance.html' + (page ? '?game='+page : ''));
      }
    }catch(e){ /* ignore transient network errors */ }
  }, intervalMs);
}

// ── TopLuck loading animation: two googly eyes tracking a wandering dot ──
// Pure JS + requestAnimationFrame (no video, no per-frame network/DOM thrash).
// Loops forever until .stop() is called. Use anywhere a loading state is shown
// (shop gift list, admin panel splash, etc.) instead of a static logo/spinner.
//   const loader = TL_mountEyesLoader(document.getElementById('my-container'));
//   ...later: loader.stop();
function TL_mountEyesLoader(container, opts){
  opts = opts || {};
  const W = opts.width || 220, H = opts.height || 130;
  const eyeR = opts.eyeR || 30, pupilR = opts.pupilR || 12, gap = opts.gap || 16;
  const cx = W/2, ey = H/2 + 4;
  const leftPos  = {x: cx - eyeR - gap/2, y: ey};
  const rightPos = {x: cx + eyeR + gap/2, y: ey};

  container.innerHTML = '';
  container.style.cssText = `position:relative;width:${W}px;height:${H}px;margin:0 auto;overflow:visible;`;

  function mkEye(pos){
    const eye = document.createElement('div');
    eye.style.cssText = `position:absolute;left:${pos.x-eyeR}px;top:${pos.y-eyeR}px;width:${eyeR*2}px;height:${eyeR*2}px;
      border-radius:50%;background:#fff;box-shadow:0 4px 14px rgba(20,40,90,.18);transform-origin:center;`;
    const pupil = document.createElement('div');
    pupil.style.cssText = `position:absolute;left:50%;top:50%;width:${pupilR*2}px;height:${pupilR*2}px;
      margin:${-pupilR}px 0 0 ${-pupilR}px;border-radius:50%;background:${opts.pupilColor||'#1A2040'};`;
    eye.appendChild(pupil);
    container.appendChild(eye);
    return {eye, pupil, pos};
  }
  const eyes = [mkEye(leftPos), mkEye(rightPos)];

  const dot = document.createElement('div');
  dot.style.cssText = `position:absolute;width:15px;height:15px;border-radius:50%;
    background:${opts.dotColor||'#FFD400'};box-shadow:0 0 10px rgba(255,212,0,.7);opacity:0;`;
  container.appendChild(dot);

  // Path the dot follows over one full loop (fractions of the cycle). Kept well
  // clear of both eye circles at all times — it passes near, never touches.
  const path = [
    {t:0.00, x:cx,      y:ey,    vis:0},
    {t:0.08, x:W+12,    y:6,     vis:0},
    {t:0.11, x:W-8,     y:4,     vis:1},
    {t:0.22, x:cx+42,   y:-4,    vis:1},
    {t:0.32, x:cx,      y:-10,   vis:1},
    {t:0.40, x:cx-42,   y:0,     vis:1},
    {t:0.46, x:cx,      y:-14,   vis:1},   // closest pass — directly above the gap, never touching
    {t:0.54, x:cx+70,   y:-26,   vis:1},   // starts accelerating away
    {t:0.60, x:W+40,    y:16,    vis:1},   // fast outward swirl
    {t:0.65, x:W+14,    y:H+14,  vis:1},
    {t:0.70, x:cx,      y:H+18,  vis:1},
    {t:0.75, x:cx,      y:ey,    vis:1},
    {t:0.79, x:cx,      y:ey,    vis:0},
    {t:1.00, x:cx,      y:ey,    vis:0},
  ];
  function smoothstep(a,b,t){ return a + (b-a) * (t*t*(3-2*t)); }
  function samplePath(frac){
    for(let i=0;i<path.length-1;i++){
      const a=path[i], b=path[i+1];
      if(frac>=a.t && frac<=b.t){
        const local=(frac-a.t)/((b.t-a.t)||1);
        return {x:smoothstep(a.x,b.x,local), y:smoothstep(a.y,b.y,local), vis:smoothstep(a.vis,b.vis,local)};
      }
    }
    return {x:cx, y:ey, vis:0};
  }

  // Blinks: one at rest, one exactly at the closest pass, two near the end.
  const blinkTimes = [0.03, 0.46, 0.85, 0.91];
  function blinkEnvelope(frac, cycle){
    let env = 0;
    for(const bt of blinkTimes){
      let dt = Math.min(Math.abs(frac-bt), Math.abs(frac-bt-1), Math.abs(frac-bt+1)) * cycle;
      if(dt < 120){ env = Math.max(env, 1 - dt/120); }
    }
    return env;
  }

  const CYCLE = opts.cycle || 8200;
  let startTs = null, raf = null, stopped = false;
  function frame(ts){
    if(stopped) return;
    if(startTs===null) startTs = ts;
    const frac = ((ts-startTs) % CYCLE) / CYCLE;
    const p = samplePath(frac);

    dot.style.left = (p.x - 7.5) + 'px';
    dot.style.top  = (p.y - 7.5) + 'px';
    dot.style.opacity = p.vis;

    // Track more intently (bigger pupil deflection) right as the dot passes closest overhead
    const boost = (frac>0.40 && frac<0.52) ? 1.3 : 1;

    eyes.forEach(({pupil,pos})=>{
      const dx=p.x-pos.x, dy=p.y-pos.y;
      const dist=Math.hypot(dx,dy) || 1;
      const maxOff=(eyeR-pupilR-4)*boost;
      const off=Math.min(maxOff, dist*0.22*boost);
      pupil.style.transform = `translate(${(dx/dist)*off*p.vis}px, ${(dy/dist)*off*p.vis}px)`;
    });

    const blink = blinkEnvelope(frac, CYCLE);
    eyes.forEach(({eye})=>{ eye.style.transform = `scaleY(${1-blink*0.85})`; });

    raf = requestAnimationFrame(frame);
  }
  raf = requestAnimationFrame(frame);
  return { stop(){ stopped=true; if(raf) cancelAnimationFrame(raf); } };
}

// ── Shared sticker cache (IndexedDB) + shop prefetch ──
// Lets main.html warm the gift catalog + decoded .tgs stickers in the background
// while the user browses, so shop.html can render everything instantly and
// animated on open instead of showing emoji first and swapping in the animation.
const TL_CACHE_DB = 'tl_cache', TL_CACHE_STORE = 'stickers';
let _tlDbPromise = null;
function TL_idbOpen(){
  if(_tlDbPromise) return _tlDbPromise;                 // одно соединение на страницу, а не новое на каждый get/set
  _tlDbPromise = new Promise((resolve,reject)=>{
    const req = indexedDB.open(TL_CACHE_DB, 1);
    req.onupgradeneeded = () => { req.result.createObjectStore(TL_CACHE_STORE); };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => { _tlDbPromise = null; reject(req.error); };
  });
  return _tlDbPromise;
}
async function TL_idbGet(key){
  try{
    const db = await TL_idbOpen();
    return await new Promise((resolve,reject)=>{
      const tx = db.transaction(TL_CACHE_STORE,'readonly');
      const req = tx.objectStore(TL_CACHE_STORE).get(key);
      req.onsuccess = () => resolve(req.result || null);
      req.onerror = () => reject(req.error);
    });
  }catch(e){ return null; }
}
async function TL_idbSet(key, value){
  try{
    const db = await TL_idbOpen();
    return await new Promise((resolve,reject)=>{
      const tx = db.transaction(TL_CACHE_STORE,'readwrite');
      tx.objectStore(TL_CACHE_STORE).put(value, key);
      tx.oncomplete = () => resolve(true);
      tx.onerror = () => reject(tx.error);
    });
  }catch(e){ return false; }
}
function TL_loadScriptOnce(src){
  return new Promise((resolve,reject)=>{
    if(document.querySelector(`script[src="${src}"]`)){ resolve(); return; }
    const s=document.createElement('script');
    s.src=src; s.onload=()=>resolve(); s.onerror=()=>reject(new Error('load failed: '+src));
    document.head.appendChild(s);
  });
}
async function TL_prefetchShop(){
  try{
    const [giftsRes, nftRes] = await Promise.all([
      fetch('/api/gifts').then(r=>r.json()).catch(()=>({gifts:[]})),
      fetch('/api/nft_gallery').then(r=>r.json()).catch(()=>({nfts:[]})),
    ]);
    const gifts = giftsRes.gifts || [];
    const nfts = nftRes.nfts || [];
    try{
      sessionStorage.setItem('tl_shop_gifts_cache', JSON.stringify({ts:Date.now(), gifts}));
      sessionStorage.setItem('tl_shop_nft_cache', JSON.stringify({ts:Date.now(), nfts}));
    }catch(e){}

    const items = [...gifts, ...nfts.map(n=>({sticker_file_id:n.sticker_file_id, sticker_is_video:n.is_video, sticker_is_animated:n.is_animated}))];
    const animated = items.filter(g=>g.sticker_file_id && (g.sticker_is_animated||g.is_animated));
    const others   = items.filter(g=>g.sticker_file_id && !(g.sticker_is_animated||g.is_animated));

    // Прогреваем ТОЛЬКО сырые байты (без распаковки и JSON.parse) и не пачкой, а по одному с паузами —
    // главный поток не занят, главная страница не лагает. Декодирует и анимирует магазин уже лениво.
    const pause = ms => new Promise(r=>setTimeout(r,ms));
    if(navigator.connection && navigator.connection.saveData) return;
    // уже сконвертированные сервером WebP/WebM — просто прогреваем кеш браузера (первые 24, по одному)
    let warmed=0;
    for(const g of gifts){ if(!g.media_url||warmed>=24)continue; warmed++;
      try{ await fetch(g.media_url).then(r=>r.blob()); }catch(e){}
      await pause(80);
    }
    for(const g of animated){ if(g.media_url) continue;
      try{
        if(await TL_idbGet('b:'+g.sticker_file_id) || await TL_idbGet(g.sticker_file_id)) continue;
        const buf = await fetch('/api/sticker/'+g.sticker_file_id).then(r=>r.arrayBuffer());
        await TL_idbSet('b:'+g.sticker_file_id, buf);
      }catch(e){ /* shop.html просто скачает этот стикер сам */ }
      await pause(120);
    }
    for(const g of others){ if(g.media_url) continue;
      try{ await fetch('/api/sticker/'+g.sticker_file_id).then(r=>r.blob()); }catch(e){}
      await pause(80);
    }
  }catch(e){ /* prefetch is best-effort, never blocks anything */ }
}


// ── Тёмная тема: шапка и фон Telegram-окна тоже чёрные ──
(function TL_applyTheme(){
  try{
    const t=window.Telegram&&window.Telegram.WebApp; if(!t)return;
    if(t.setHeaderColor)t.setHeaderColor('#000000');
    if(t.setBackgroundColor)t.setBackgroundColor('#000000');
    if(t.setBottomBarColor)t.setBottomBarColor('#000000');
  }catch(e){}
})();


// ── Ошибки JS из приложения -> админ-панель, вкладка «Группа» -> «Ошибки» ──
(function(){
  let sent=0;const seen=new Set();
  function report(msg,where){
    try{
      msg=String(msg||'');if(!msg||msg==='Script error.'||sent>=5)return;
      const k=msg+'|'+where;if(seen.has(k))return;seen.add(k);sent++;
      fetch('/api/client_error',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({page:location.pathname.split('/').pop()||'index',msg:msg.slice(0,500),where:where||''})}).catch(()=>{});
    }catch(e){}
  }
  window.addEventListener('error',e=>{if(e.target&&e.target!==window)return;report(e.message,(e.filename||'').split('/').pop()+':'+e.lineno+':'+e.colno);});
  window.addEventListener('unhandledrejection',e=>report('Promise: '+((e.reason&&e.reason.message)||e.reason),''));
})();


/* ── Общий фон: assets/textures/sky.svg (у игр — свой из assets/textures/bg/) ── */
(function(){
  function apply(){
    if(document.getElementById('tl-sky-bg')||/admin/i.test(location.pathname))return;
    /* свой фон у каждой игры: assets/textures/bg/<имя>.svg (остальные страницы — sky.svg) */
    var GAME_BG={european_roulette:'roulette',mines:'mines',tower:'tower',gta_roulette:'pvp',blackjack:'blackjack',plinko:'plinko',rocket:'rocket',cases:'cases'};
    var pg=(location.pathname.split('/').pop()||'').replace(/\.html$/,'');
    var bgUrl=GAME_BG[pg]?'assets/textures/bg/'+GAME_BG[pg]+'.svg':'assets/textures/sky.svg';
    var st=document.createElement('style');
    st.id='tl-sky-style';
    st.textContent='html,body{background:transparent!important}'+
      '#tl-sky-bg{position:fixed;inset:0;z-index:-1;pointer-events:none;background:#0A0A0A url('+bgUrl+') center top/cover no-repeat}';
    document.head.appendChild(st);                 // в конец head — перекрывает старые стили страниц
    var d=document.createElement('div');d.id='tl-sky-bg';
    document.body.insertBefore(d,document.body.firstChild);
  }
  if(document.body)apply();else document.addEventListener('DOMContentLoaded',apply);
})();


/* Запасной вариант для эмодзи-картинок: если файл не загрузился — показываем обычный эмодзи */
function emoFallback(img,ch){try{var sp=document.createElement("span");sp.textContent=ch;img.replaceWith(sp);}catch(e){}}


/* ── Экранирование пользовательских строк перед вставкой в innerHTML (имена игроков и т.п.) ── */
window.escHtml=function(v){return String(v==null?'':v).replace(/[&<>"']/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});};

/* ── Плавный баланс: любое изменение числа в #r-bal / #prof-bal / [data-tl-bal] — счётчик + подсветка ──
   Ничего менять в играх не нужно: следим за самим элементом. Первое значение (загрузка страницы) не анимируем. */
(function(){
  var css=document.createElement('style');
  css.textContent='@keyframes tlUp{0%{text-shadow:0 0 0 rgba(74,222,128,0)}30%{text-shadow:0 0 14px rgba(74,222,128,.95);color:#4ADE80}100%{text-shadow:0 0 0 rgba(74,222,128,0)}}'+
    '@keyframes tlDown{0%{text-shadow:0 0 0 rgba(255,84,112,0)}30%{text-shadow:0 0 14px rgba(255,84,112,.95);color:#FF5470}100%{text-shadow:0 0 0 rgba(255,84,112,0)}}'+
    '.tl-up{animation:tlUp .9s ease}.tl-down{animation:tlDown .9s ease}';
  (document.head||document.documentElement).appendChild(css);
  function num(t){var n=parseInt(String(t).replace(/[^\d-]/g,''),10);return isNaN(n)?null:n;}
  function watch(el){
    if(!el||el._tlw||!window.MutationObserver)return; el._tlw=1;
    var last=num(el.textContent),shown=last,raf=0,seen=false,mo;
    function put(v){shown=v;el.textContent=v;mo.takeRecords();}      // своё изменение не считаем новым событием
    mo=new MutationObserver(function(){
      var now=num(el.textContent);
      if(now===null){last=shown=null;return;}
      if(!seen){seen=true;last=shown=now;return;}
      if(now===last)return;
      var from=shown==null?now:shown,to=now,t0=performance.now(),D=Math.min(900,350+Math.abs(to-from)/6);
      last=to;cancelAnimationFrame(raf);
      el.classList.remove('tl-up','tl-down');void el.offsetWidth;el.classList.add(to>from?'tl-up':'tl-down');
      put(from);
      (function f(n){var k=Math.min(1,(n-t0)/D);put(k>=1?to:Math.round(from+(to-from)*(1-Math.pow(1-k,3))));if(k<1)raf=requestAnimationFrame(f);})(t0);
    });
    mo.observe(el,{childList:true,characterData:true,subtree:true});
  }
  function init(){['r-bal','prof-bal'].forEach(function(id){watch(document.getElementById(id));});
    var l=document.querySelectorAll('[data-tl-bal]');for(var i=0;i<l.length;i++)watch(l[i]);}
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);else init();
})();
