(() => {
  'use strict';
  const body = document.body;
  const page = body.dataset.page || 'home';
  const contentId = body.dataset.contentId;
  const state = { home: null, user: null, favorites: new Set(), searchTimer: null };
  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];
  const esc = (v = '') => String(v).replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
  const icon = name => ({play:'<svg viewBox="0 0 24 24"><path d="m8 5 11 7-11 7z"/></svg>', info:'<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 11v6m0-10v.2"/></svg>', plus:'<svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>'}[name] || '');
  const csrf = () => decodeURIComponent((document.cookie.match(/(?:^|; )stream_csrf=([^;]*)/) || [,''])[1]);
  async function api(url, options = {}) {
    options.headers = {...(options.headers || {})};
    if (options.body && !(options.body instanceof FormData)) options.headers['Content-Type'] = 'application/json';
    if (!['GET','HEAD'].includes((options.method || 'GET').toUpperCase())) options.headers['X-CSRF-Token'] = csrf();
    const controller = window.AbortController ? new AbortController() : null;
    const timeout = controller ? setTimeout(() => controller.abort(), 15000) : null;
    if (controller) options.signal = options.signal || controller.signal;
    let response;
    try { response = await fetch(url, options); }
    catch (error) {
      if (error.name === 'AbortError') throw new Error('انتهت مهلة الاتصال بالخادم. تحقق من الشبكة ثم أعد المحاولة.');
      throw new Error('تعذر الاتصال بالخادم. أعد تحميل الصفحة.');
    } finally { clearTimeout(timeout); }
    let result; try { result = await response.json(); } catch { result = {ok:false,error:{message:'استجابة غير صالحة من الخادم.'}}; }
    if (!response.ok || !result.ok) { const error = new Error(result.error?.message || 'تعذر إتمام العملية.'); error.code = result.error?.code; error.status = response.status; throw error; }
    return result.data;
  }
  function toast(message, type = 'success') {
    const el = document.createElement('div'); el.className = `toast ${type}`; el.textContent = message; $('#toasts').append(el);
    setTimeout(() => { el.style.opacity = 0; setTimeout(() => el.remove(), 250); }, 3800);
  }
  function image(item) { return esc(item.poster || item.backdrop || ''); }
  function typeLabel(item) { return item.type === 'series' ? 'مسلسل' : item.type === 'episode' ? `م${item.season_number || 1} · ح${item.episode_number || 1}` : 'فيلم'; }
  function href(item) {
    if (item.type === 'episode') return `/watch/${encodeURIComponent(item.id || item.content_id)}`;
    return `/${item.type === 'series' ? 'series' : 'movie'}/${encodeURIComponent(item.id || item.content_id)}`;
  }
  function card(item, {rank = false, progress = false} = {}) {
    const id = item.id || item.content_id;
    const active = state.favorites.has(id);
    const playable = item.playable !== false;
    const percent = Math.max(0, Math.min(100, item.percent || 0));
    return `<article class="content-card" tabindex="0" data-id="${esc(id)}" data-href="${href(item)}">
      <div class="poster-wrap"><img src="${image(item)}" alt="${esc(item.title || item.parent_title)}" loading="lazy">
        ${playable ? '' : '<span class="availability-badge">بانتظار المصدر</span>'}
        <div class="card-overlay"><button class="mini-play" ${playable ? `data-watch="${esc(id)}"` : 'data-unavailable'} aria-label="${playable ? 'تشغيل' : 'غير متاح للتشغيل'}"></button><button class="favorite-mini ${active?'active':''}" data-favorite="${esc(id)}" aria-label="إضافة إلى قائمتي">${active?'♥':'♡'}</button></div>
        ${progress ? `<div class="progress-bar"><i style="width:${percent}%"></i></div>` : ''}
      </div><div class="card-copy"><h3>${esc(item.parent_title || item.title)}</h3><p><span>${esc(item.year || typeLabel(item))}</span><i class="dot"></i><span>${item.rating ? `★ ${Number(item.rating).toFixed(1)}` : progress ? `${Math.round(percent)}%` : esc(typeLabel(item))}</span></p></div>
    </article>`;
  }
  function bindCards(root = document) {
    $$('.content-card', root).forEach(el => {
      el.addEventListener('click', e => { if (!e.target.closest('button')) location.href = el.dataset.href; });
      el.addEventListener('keydown', e => { if (e.key === 'Enter') location.href = el.dataset.href; });
    });
    $$('[data-watch]', root).forEach(btn => btn.addEventListener('click', e => { e.stopPropagation(); location.href = `/watch/${encodeURIComponent(btn.dataset.watch)}`; }));
    $$('[data-unavailable]', root).forEach(btn => btn.addEventListener('click', e => { e.stopPropagation(); toast('لم يربط المدير ملف فيديو بهذا المحتوى بعد.', 'error'); }));
    $$('[data-favorite]', root).forEach(btn => btn.addEventListener('click', async e => {
      e.stopPropagation(); if (!state.user) return openModal('authModal');
      try { const out = await api(`/api/user/favorites/${encodeURIComponent(btn.dataset.favorite)}`, {method:'POST'}); btn.classList.toggle('active', out.active); btn.textContent = out.active ? '♥' : '♡'; out.active ? state.favorites.add(btn.dataset.favorite) : state.favorites.delete(btn.dataset.favorite); toast(out.active ? 'أضيف إلى قائمتك' : 'أزيل من قائمتك'); }
      catch (err) { toast(err.message, 'error'); }
    }));
  }
  function renderHero(item) {
    if (!item) return;
    $('#heroBackdrop').style.backgroundImage = `url("${item.backdrop || item.poster || ''}")`;
    $('#heroContent').classList.remove('skeleton-group');
    $('#heroContent').innerHTML = `<span class="eyebrow">اختيار المحررين · ${esc(typeLabel(item))}</span><h1>${esc(item.title)}</h1>
      <div class="hero-meta"><span class="rating">★ ${Number(item.rating || 0).toFixed(1)}</span><span>${esc(item.year || '')}</span><span class="meta-pill">+13</span><span>${esc((item.genres || []).slice(0,2).join(' · '))}</span></div>
      <p class="hero-description">${esc(item.description)}</p><div class="hero-actions">${item.playable ? `<a class="button primary" href="/watch/${encodeURIComponent(item.id)}">${icon('play')} شاهد الآن</a>` : '<button class="button primary" data-unavailable>لم يُضف مصدر تشغيل بعد</button>'}<a class="button glass" href="${href(item)}">${icon('info')} التفاصيل</a><button class="button glass round" data-favorite="${esc(item.id)}" aria-label="إضافة إلى قائمتي">${state.favorites.has(item.id)?'♥':icon('plus')}</button></div>`;
    bindCards($('#heroContent'));
    const fav = $('[data-favorite]', $('#heroContent'));
    if (fav) fav.addEventListener('click', async () => {
      if (!state.user) return openModal('authModal');
      try { const out = await api(`/api/user/favorites/${item.id}`, {method:'POST'}); out.active?state.favorites.add(item.id):state.favorites.delete(item.id); fav.innerHTML = out.active?'♥':icon('plus'); toast(out.active?'أضيف إلى قائمتك':'أزيل من قائمتك'); } catch(e){toast(e.message,'error');}
    });
  }
  function setRail(name, items, options = {}) {
    const section = $(`[data-section="${name}"]`); if (!section) return;
    if (!items?.length) { section.classList.add('hidden'); return; }
    section.classList.remove('hidden','skeleton-rail');
    const target = $('.cards, .genre-grid', section);
    target.innerHTML = name === 'genres' ? items.map((g,i) => `<a class="genre-card" href="/search?genre=${encodeURIComponent(g)}"><i>0${i+1}</i><b>${esc(g)}</b></a>`).join('') : items.map(x => card(x, options)).join('');
    bindCards(target);
  }
  async function loadHome() {
    try {
      const data = await api('/api/home'); state.home = data; state.user = data.user; state.favorites = new Set(data.favorites || []); updateAccount();
      renderHero(data.featured); setRail('continue_watching', data.continue_watching, {progress:true}); setRail('trending', data.trending, {rank:true});
      ['popular','recent','movies','series','episodes','recommended','genres'].forEach(key => setRail(key, data[key]));
      routePage(data);
    } catch (err) {
      $('#heroContent').classList.remove('skeleton-group');
      $('#heroContent').innerHTML = `<span class="eyebrow">تعذر الاتصال</span><h1>لم تكتمل عملية التحميل</h1><p class="hero-description">${esc(err.message)}</p><button class="button primary" id="retryHome">إعادة المحاولة</button>`;
      $('#rails').innerHTML = `<div class="load-error">تعذر تحميل المكتبة حالياً.</div>`;
      $('#retryHome').addEventListener('click', () => location.reload());
      toast(err.message,'error');
    }
  }
  function routePage(data) {
    $$('.main-nav a').forEach(a => a.classList.toggle('active', a.dataset.route === page));
    if (page === 'home' || page === 'detail') { if (page === 'detail') loadDetail(contentId); return; }
    $('#hero').classList.add('hidden'); $('#routeTitle').classList.remove('hidden'); $('#rails').innerHTML = '';
    const heading = {movies:['الأفلام','سينما منتقاة لكل مزاج.'],series:['المسلسلات','عوالم كاملة وحكايات تستمر.'],favorites:['قائمتي','كل ما حفظته في مكان واحد.'],history:['سجل المشاهدة','ارجع إلى ما شاهدته وتابع من حيث توقفت.'],search:['البحث','اكتشف ما تريد مشاهدته.']}[page] || ['المكتبة',''];
    $('#routeTitle h1').textContent = heading[0]; $('#routeTitle p').textContent = heading[1];
    let items = page === 'movies' ? data.movies : page === 'series' ? data.series : page === 'favorites' ? [...data.movies,...data.series].filter(x => state.favorites.has(x.id)) : page === 'history' ? data.continue_watching : [];
    if (page === 'search') {
      $('#rails').innerHTML = `<div class="search-page"><input id="pageSearch" type="search" placeholder="اكتب اسم فيلم أو مسلسل..." autofocus><div id="searchGrid" class="page-grid"></div></div>`;
      const input = $('#pageSearch'); input.style.cssText='width:100%;padding:17px 20px;border:1px solid var(--line);border-radius:16px;background:var(--surface);color:white;outline:0;margin-bottom:28px';
      input.value = new URLSearchParams(location.search).get('q') || '';
      const genre = new URLSearchParams(location.search).get('genre'); if (genre) { input.value=genre; runPageSearch('',genre); } else if(input.value.length>1) runPageSearch(input.value);
      input.addEventListener('input', () => { clearTimeout(state.searchTimer); state.searchTimer=setTimeout(()=>runPageSearch(input.value),250); }); return;
    }
    if (!state.user && ['favorites','history'].includes(page)) { $('#emptyState').classList.remove('hidden'); $('#emptyState h2').textContent='سجّل الدخول أولاً'; $('#emptyState p').textContent='يمكنك مزامنة قائمتك وسجل المشاهدة بعد تسجيل الدخول.'; $('#emptyState').insertAdjacentHTML('beforeend','<button class="button primary" id="emptyLogin">تسجيل الدخول</button>'); $('#emptyLogin').onclick=()=>openModal('authModal'); return; }
    if (!items.length) { $('#emptyState').classList.remove('hidden'); return; }
    $('#rails').innerHTML = `<div class="page-grid">${items.map(x=>card(x,{progress:page==='history'})).join('')}</div>`; bindCards($('#rails'));
  }
  async function runPageSearch(q, genre='') {
    const grid=$('#searchGrid'); if(!grid)return; grid.innerHTML='<p>جارٍ البحث...</p>';
    try { const items=await api(`/api/search?q=${encodeURIComponent(q)}&genre=${encodeURIComponent(genre)}`); grid.innerHTML=items.length?items.map(x=>card(x)).join(''):'<div class="empty-state"><h2>لم نجد نتائج</h2><p>جرّب كلمات أخرى.</p></div>'; bindCards(grid); } catch(e){grid.innerHTML=`<p>${esc(e.message)}</p>`;}
  }
  async function loadDetail(id) {
    $('#hero').classList.add('hidden'); $('#rails').classList.add('hidden'); $('#detailView').classList.remove('hidden');
    try {
      const item=await api(`/api/content/${encodeURIComponent(id)}`); const isSeries=item.type==='series'; const first=item.episodes?.find(episode => episode.playable);
      $('#detailView').innerHTML=`<div class="detail-bg" style="background-image:url('${esc(item.backdrop||item.poster)}')"></div><div class="detail-copy"><span class="eyebrow">${esc(typeLabel(item))} · ${esc((item.genres||[]).join(' / '))}</span><h1>${esc(item.title)}</h1><div class="detail-meta"><span class="rating">★ ${Number(item.rating||0).toFixed(1)}</span><span>${esc(item.year||'')}</span><span>${item.runtime?`${item.runtime} دقيقة`:isSeries?`${item.seasons?.length||0} مواسم`:''}</span></div><p>${esc(item.description||'لا يوجد وصف متاح.')}</p><div class="hero-actions">${item.playable ? `<a class="button primary" href="/watch/${encodeURIComponent(first?.id||item.id)}">${icon('play')} ابدأ المشاهدة</a>` : '<button class="button primary" data-unavailable>بانتظار ربط ملف الفيديو</button>'}<button class="button glass" data-detail-favorite="${esc(item.id)}">${item.favorite?'♥ إزالة من قائمتي':icon('plus')+' أضف إلى قائمتي'}</button></div>${isSeries?renderSeasons(item):''}</div>`;
      bindSeasonTabs(item); bindCards($('#detailView')); const fav=$('[data-detail-favorite]'); fav.onclick=async()=>{if(!state.user)return openModal('authModal');try{const out=await api(`/api/user/favorites/${item.id}`,{method:'POST'});fav.innerHTML=out.active?'♥ إزالة من قائمتي':icon('plus')+' أضف إلى قائمتي';toast(out.active?'أضيف إلى قائمتك':'أزيل من قائمتك');}catch(e){toast(e.message,'error')}};
      if(item.similar?.length){$('#detailView').insertAdjacentHTML('afterend',`<section class="content-rail" id="similarRail"><div class="section-head"><div><span>اكتشف المزيد</span><h2>محتوى مشابه</h2></div></div><div class="cards">${item.similar.map(x=>card(x)).join('')}</div></section>`);bindCards($('#similarRail'));}
    } catch(e){$('#detailView').innerHTML=`<div class="load-error">${esc(e.message)}</div>`;}
  }
  function renderSeasons(item){const seasons=item.seasons||[];return `<div class="seasons-block"><div class="season-tabs">${seasons.map((s,i)=>`<button class="season-tab ${i?'':'active'}" data-season="${s}">الموسم ${s}</button>`).join('')}</div><div class="episode-list"></div></div>`}
  function bindSeasonTabs(item){const list=$('.episode-list'); if(!list)return; const show=s=>{const eps=item.episodes.filter(e=>e.season_number==s);list.innerHTML=eps.map(e=>`<article class="episode-row"><span class="episode-number">${e.episode_number}</span><div><h4>${esc(e.title)}</h4><p>${e.runtime||0} دقيقة · ${esc(e.description||'')}</p></div>${e.playable?`<a class="button glass" href="/watch/${encodeURIComponent(e.id)}">${icon('play')} مشاهدة</a>`:'<span class="meta-pill">بانتظار المصدر</span>'}</article>`).join('')}; $$('.season-tab').forEach(t=>t.onclick=()=>{$$('.season-tab').forEach(x=>x.classList.remove('active'));t.classList.add('active');show(t.dataset.season)}); if(item.seasons?.length)show(item.seasons[0]);}
  function openModal(id){const el=$('#'+id);el.classList.add('open');el.setAttribute('aria-hidden','false');setTimeout(()=>$('input',el)?.focus(),100)}
  function closeModal(id){const el=$('#'+id);el.classList.remove('open');el.setAttribute('aria-hidden','true')}
  async function refreshUser(){try{state.user=await api('/api/user/me');if(state.user)state.favorites=new Set(state.user.favorites||[]);updateAccount();}catch{}}
  function updateAccount(){const u=state.user;const initial=(u?.display_name||'ز').trim()[0];$('#accountInitial').textContent=initial;$('#menuInitial').textContent=initial;$('#menuName').textContent=u?.display_name||'زائر';$('#menuRole').textContent=u?({super_admin:'مدير عام',content_manager:'مدير محتوى',storage_manager:'مدير تخزين',viewer:'مشاهد'}[u.role]||u.role):'سجّل الدخول للمزامنة';$('#logoutButton').classList.toggle('hidden',!u);$('#loginMenuButton').classList.toggle('hidden',!!u);$('#adminLink').classList.toggle('hidden',!u||u.role==='viewer');}
  $('#showPublicPassword').addEventListener('change', e => { $('#publicPassword').type = e.target.checked ? 'text' : 'password'; });
  $('#loginForm').addEventListener('submit',async e=>{e.preventDefault();const form=e.currentTarget;form.classList.add('loading');$('#loginError').textContent='';const data=Object.fromEntries(new FormData(form));try{const out=await api('/api/user/login',{method:'POST',body:JSON.stringify(data)});state.user=out.user;updateAccount();closeModal('authModal');toast('مرحباً بعودتك');setTimeout(()=>location.reload(),450)}catch(err){$('#loginError').textContent=err.message}finally{form.classList.remove('loading')}});
  $('#logoutButton').onclick=async()=>{try{await api('/api/user/logout',{method:'POST',body:'{}'});location.href='/'}catch(e){toast(e.message,'error')}};
  $('#loginMenuButton').onclick=()=>{ $('#accountMenu').classList.remove('open');openModal('authModal') };
  $('[data-scroll]')?.addEventListener('click',e=>document.getElementById(e.currentTarget.dataset.scroll)?.scrollIntoView());
  $$('[data-close]').forEach(el=>el.onclick=()=>closeModal(el.dataset.close));
  $('#accountButton').onclick=e=>{e.stopPropagation();$('#accountMenu').classList.toggle('open');$('#searchPopover').classList.remove('open')};
  $('#searchToggle').onclick=e=>{e.stopPropagation();$('#searchPopover').classList.toggle('open');$('#accountMenu').classList.remove('open');if($('#searchPopover').classList.contains('open'))$('#globalSearch').focus()};
  document.addEventListener('click',e=>{if(!e.target.closest('.account-menu,.profile-button'))$('#accountMenu').classList.remove('open');if(!e.target.closest('.search-popover,.icon-button'))$('#searchPopover').classList.remove('open')});
  $('#globalSearch').addEventListener('input',e=>{clearTimeout(state.searchTimer);const q=e.target.value.trim();if(q.length<2){$('#quickResults').innerHTML='';return}state.searchTimer=setTimeout(async()=>{try{const items=await api(`/api/search?q=${encodeURIComponent(q)}`);$('#quickResults').innerHTML=items.slice(0,5).map(x=>`<a class="quick-result" href="${href(x)}"><img src="${image(x)}"><span><b>${esc(x.title)}</b><small>${esc(typeLabel(x))} · ${esc(x.year||'')}</small></span></a>`).join('')}catch{}},250)});
  $('#globalSearch').addEventListener('keydown',e=>{if(e.key==='Enter')location.href=`/search?q=${encodeURIComponent(e.target.value)}`});
  addEventListener('scroll',()=>$('#siteHeader').classList.toggle('scrolled',scrollY>35),{passive:true});
  addEventListener('keydown',e=>{if(e.key==='Escape'){$$('.modal-layer.open').forEach(x=>closeModal(x.id));$('#accountMenu').classList.remove('open')}});
  refreshUser(); loadHome();
})();
