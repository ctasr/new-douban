/* 页面只通过本站 JSON API 读写 PostgreSQL 中的数据。 */
(() => {
  'use strict';
  const main = document.getElementById('main');
  const accountNav = document.getElementById('account-nav');
  const dialog = document.getElementById('action-dialog');
  const dialogBody = document.getElementById('dialog-body');
  const notification = document.getElementById('notifications');
  const readTimeoutMs = 15000;
  const writeTimeoutMs = 20000;
  let session = {user: null, csrf_token: ''};
  let renderId = 0;
  let toastTimer;
  let activeHash = '';
  let bookOrigin = null;
  let listOrigin = null;
  let reviewDrafts = new Map();
  const pendingReviews = new Map();
  const accountEvents = typeof BroadcastChannel === 'function' ? new BroadcastChannel('douban-account') : null;
  let initialSession = null;
  let sessionCheck = 0;
  let accountRevision = 0;
  let verifyingAccount = false;
  const unknownWrite = error => error.code==='write_timeout' || error.code==='write_uncertain';
  let currentDetail = null;
  let dialogContext = null;
  let listLookup = null;
  let hasUnsavedInput = false;
  let restoringHash = false;
  const kindMeta = {
    book: {label:'图书', credit:'作者', activity:'阅读', record:'记录这本书',
           statuses:{wish:'想读', doing:'在读', done:'读过'}},
    movie: {label:'电影', credit:'导演', activity:'观影', record:'记录这部电影',
            statuses:{wish:'想看', doing:'在看', done:'看过'}},
    music: {label:'音乐', credit:'表演者', activity:'收听', record:'记录这张专辑',
            statuses:{wish:'想听', doing:'在听', done:'听过'}}
  };
  const metaOf = work => kindMeta[work?.kind] || kindMeta.book;
  const mixedStatusNames = {wish:'想读 / 想看 / 想听', doing:'进行中', done:'已完成'};
  const statusLabels = work => metaOf(work).statuses;
  const workKinds = Object.fromEntries(Object.entries(kindMeta).map(([key,meta])=>[key,meta.label]));
  const hasMedia = kinds => items(kinds).some(kind=>kind==='movie' || kind==='music');
  const isMixed = () => hasMedia(session.kinds);
  const itemCount = count => count + (isMixed() ? ' 部作品' : ' 本书');
  const escape = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
  const e = escape;
  function workMetadata(work) {
    const meta = metaOf(work);
    const creator = work.creator || work.author;
    return e([meta.label, creator && meta.credit + ' ' + creator, work.year && work.year + ' 年']
      .filter(Boolean).join(' · '));
  }
  const number = value => Number(value) || 0;
  const eq = (a, b) => String(a) === String(b);
  const items = value => Array.isArray(value) ? value : (value?.items || []);
  const nameOf = user => user?.nickname || user?.username || '用户';
  const initial = user => e(Array.from(nameOf(user))[0] || '读');
  const signedIn = () => !!session.user;
  const queryString = obj => new URLSearchParams(Object.entries(obj).filter(([, v]) => v !== undefined && v !== null && v !== '')).toString();
  const href = (path, params = {}) => `#/${path}${queryString(params) ? '?' + queryString(params) : ''}`;
  const isCatalogRoute = hash => /^#\/(works|ranking)(\?|$)/.test(hash);
  function afterLoginTarget() {
    let target=location.hash||'#/works';
    for(let i=0;i<6&&/^#\/(?:login|register)(?:\?|$)/.test(target);i++) {
      target=new URLSearchParams(target.split('?').slice(1).join('?')).get('next')||'#/works';
    }
    return /^#\/(?!login(?:\?|$)|register(?:\?|$))/.test(target)?target:'#/works';
  }
  const loginHref = () => href('login', {next:afterLoginTarget()});
  function route() {
    const hash = (location.hash || '#/works').slice(1);
    const [path, query = ''] = hash.split('?');
    return {path: path.replace(/^\//, ''), params: new URLSearchParams(query)};
  }
  function pageNumber(params, key = 'page') {
    const value = params.get(key) || '1';
    return /^[1-9][0-9]{0,5}$/.test(value) ? Number(value) : 1;
  }
  function date(value, withTime = false) {
    if (!value) return '';
    const time = new Date(value);
    if (Number.isNaN(time.getTime())) return e(value);
    return time.toLocaleString('zh-CN', withTime ? {year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'} : {year:'numeric',month:'2-digit',day:'2-digit'});
  }
  function stars(value) {
    const n = Number(value);
    return `<span class="stars" aria-label="${n} 星">${'★'.repeat(Math.max(0, Math.min(5, n)))}${'☆'.repeat(Math.max(0, 5 - n))}</span>`;
  }
  function dismissToast() {
    if (!notification.firstChild) return;
    clearTimeout(toastTimer);
    notification.replaceChildren();
  }
  document.addEventListener('pointerdown',dismissToast,true);
  document.addEventListener('keydown',dismissToast,true);
  function toast(message, isError = false) {
    clearTimeout(toastTimer);
    notification.innerHTML = `<div class="toast${isError ? ' error' : ''}">${e(message)}</div>`;
    toastTimer = setTimeout(() => {notification.innerHTML = '';}, isError ? 6500 : 3400);
  }
  // 切页时，先等会影响目标页面的写入完成。打开其他作品不必等待。
  const pendingWrites = new Map();
  function dependsOn(read, write) {
    const profile = read.startsWith('/api/users/');
    const catalog = read === '/api/works';
    const detail = read.startsWith('/api/works/');
    const list = read.startsWith('/api/lists');
    if (write.endsWith('/status') || write.endsWith('/review')) {
      const work = write.slice(0,write.lastIndexOf('/'));
      return catalog || profile || read === work ||
        (write.endsWith('/review') && (list || read === '/api/feed'));
    }
    if (write.endsWith('/follow')) return profile || read === '/api/users' || read === '/api/feed';
    if (write.endsWith('/like')) return detail || profile || read === '/api/feed';
    return write.startsWith('/api/lists') && (list || profile);
  }
  async function api(path, options = {}) {
    if (!options.method || options.method === 'GET') {
      const read = path.split('?')[0];
      const pending = [];
      for (const [request,write] of pendingWrites) {
        if (options.signal && (read === '/api/works' || write.path.endsWith('/items'))) continue;
        if (dependsOn(read,write.path)) pending.push(request);
      }
      if (pending.length) await Promise.allSettled(pending);
      options.signal?.throwIfAborted();
      return send(path,options);
    }
    if (path.startsWith('/api/auth/')) {
      const revision=accountRevision;
      try {
        const result=await send(path,{timeoutMs:writeTimeoutMs,...options});
        if(revision===accountRevision) return result;
        // 另一页已改变会话，迟到的响应不能覆盖最新登录状态。
        await refreshAccount({required:true});
        return null;
      } catch (error) {
        if (unknownWrite(error)) {
          error.message = error.code==='write_timeout' ? '请求超时，请核对登录状态后再试。' : '登录状态可能已改变，请核对当前账号。';
          await refreshAccount({afterTimeout:true,required:true});
        }
        throw error;
      }
    }
    const request = send(path,{timeoutMs:writeTimeoutMs,...options});
    pendingWrites.set(request,{path,workId:options.body?.work_id});
    try {
      return await request;
    } finally {
      pendingWrites.delete(request);
    }
  }
  async function send(path, {method = 'GET', body, signal, reviewVersion, timeoutMs = method === 'GET' ? readTimeoutMs : 0} = {}) {
    const headers = {Accept: 'application/json'};
    if (method !== 'GET') {
      headers['Content-Type'] = 'application/json';
      headers['X-CSRF-Token'] = session.csrf_token;
      if (reviewVersion) headers['X-Review-Version'] = reviewVersion;
    }
    const deadline=timeoutMs ? new AbortController() : null;
    const cancelRequest=()=>deadline.abort();
    if(deadline) {
      if(signal?.aborted)cancelRequest();
      else signal?.addEventListener('abort',cancelRequest,{once:true});
    }
    const timer=deadline && setTimeout(cancelRequest,timeoutMs);
    let response, result;
    try {
      response = await fetch('.' + path, {method, headers, credentials:'same-origin', signal:deadline?.signal ?? signal, ...(body !== undefined ? {body: JSON.stringify(body)} : {})});
      result = await response.json();
      if(typeof result?.ok!=='boolean' || (result.ok && result.data==null)) {
        throw new Error('响应内容不完整。');
      }
    } catch (error) {
      if(deadline?.signal.aborted && !signal?.aborted) {
        if(method==='GET') throw new Error('读取超时，请检查连接后重试。');
        const timeoutError = new Error('提交超时。');
        timeoutError.code = 'write_timeout';
        throw timeoutError;
      }
      // 连接可能在收到响应头之前中断，不能据此判断服务器是否已完成写入。
      if (method !== 'GET' && (!response || response.ok || response.status >= 500)) {
        const uncertain=new Error('未收到完整结果，请先确认是否已保存。');
        uncertain.code='write_uncertain';
        throw uncertain;
      }
      if (error.name === 'AbortError') throw error;
      if(response)throw new Error('服务器暂时未能返回结果，请稍后重试。');
      throw new Error('连接暂时失败，请检查服务是否运行后重试。你的输入仍然保留。');
    } finally {
      if(deadline) {
        clearTimeout(timer);
        signal?.removeEventListener('abort',cancelRequest);
      }
    }
    if (!response.ok || !result.ok) {
      const details = Object.values(result.error?.fields || {}).filter(value => typeof value === 'string');
      const message = result.error?.message || '操作未完成，请重试。';
      const error = new Error(message + (details.length ? ' ' + [...new Set(details)].join(' ') : ''));
      if (path !== '/api/session' && (result.error?.code === 'csrf_failed' || (response.status === 401 && signedIn()))) {
        refreshAccount({required:true});
      }
      error.status = response.status;
      error.code = result.error?.code;
      error.fields = result.error?.fields || {};
      throw error;
    }
    return result.data;
  }
  function changeAccount(next) {
    sessionCheck++;
    verifyingAccount=false;
    session = next;
    currentDetail = null;
    if (bookOrigin && !isCatalogRoute(bookOrigin.hash)) bookOrigin=null;
    listOrigin = null;
    reviewDrafts.clear();
    pendingReviews.clear();
    hasUnsavedInput = false;
    if (dialog.open) dialog.close();
    dialogBody.replaceChildren();
    renderAccount();
  }
  function showSessionError(message) {
    main.setAttribute('aria-busy','false');
    main.innerHTML=`<section class="panel"><h1>暂时无法连接新豆瓣</h1><div class="error-box" role="alert">${e(message)}</div><button class="button" type="button" id="start-retry">重新连接</button></section>`;
    document.getElementById('start-retry').addEventListener('click',start);
  }
  async function refreshAccount({afterTimeout=false,required=false}={}) {
    if (!session.csrf_token) {
      // 另一标签页已切换账号，不能采用切换前发出的首次会话请求。
      initialSession?.abort();
      initialSession = null;
      return start();
    }
    if(required) verifyingAccount=true;
    const check = ++sessionCheck;
    try {
      const next = await api('/api/session');
      if (check !== sessionCheck) return;
      if (!next?.csrf_token) throw new Error('未能取得登录状态。');
      verifyingAccount=false;
      if (next.user?.id === session.user?.id) {
        session = next;
        return;
      }
      changeAccount(next);
      if (afterTimeout) {
        accountEvents?.postMessage('changed');
        toast(next.user ? '已核对，当前已登录。' : '已核对，当前已退出登录。');
      } else {
        toast(next.user ? '登录账号已切换，已刷新当前页面。' : '已在其他页面退出登录。');
      }
      await refreshKeepingSearch();
    } catch (error) {
      if (check !== sessionCheck) return;
      if(!verifyingAccount) return toast('暂时无法确认登录状态，请刷新页面后再试。', true);
      // 已收到切换通知，离线时不能再显示原账号的表单或草稿。
      renderId++;
      listLookup?.abort();
      changeAccount({user:null,csrf_token:'',kinds:session.kinds});
      accountNav.replaceChildren();
      showSessionError('暂时无法确认当前账号，请重新连接。');
    }
  }
  if (accountEvents) accountEvents.onmessage = () => {
    accountRevision++;
    refreshAccount({required:true});
  };
  window.addEventListener('online',()=>{
    if(!session.csrf_token && document.getElementById('start-retry')) start();
  });
  window.addEventListener('pageshow', event => { if (event.persisted) refreshAccount(); });
  window.addEventListener('focus', () => { if (session.csrf_token) refreshAccount(); });
  async function refreshKeepingSearch() {
    // 只恢复当前页的查询条件，不在账号间传递短评、推荐语或登录表单。
    const hash = location.hash;
    const form = main.querySelector('form.search-form');
    const filters = form && new FormData(form);
    const active = document.activeElement;
    const focus = form?.contains(active) && active.name;
    const range = focus && active.type === 'search' &&
      [active.selectionStart, active.selectionEnd, active.selectionDirection];
    const update = loadRoute({preserveScroll:true});
    const token = renderId;
    await update;
    if (!filters || token !== renderId || hash !== location.hash) return;
    const refreshed = main.querySelector('form.search-form');
    if (!refreshed || refreshed.dataset.form !== form.dataset.form) return;
    for (const [key,value] of filters) {
      const field = refreshed.elements.namedItem(key);
      if (field && field.type !== 'hidden') {
        field.value = value;
        if (field.hasAttribute('data-limit')) checkLength(field);
      }
    }
    const field = focus && refreshed.elements.namedItem(focus);
    if (field && document.activeElement === document.body) {
      field.focus({preventScroll:true});
      if (range) field.setSelectionRange(...range);
    }
  }
  function renderAccount() {
    document.querySelector('.site-footer span').textContent = isMixed() ? '新豆瓣 · 作品与兴趣社区' : '新豆瓣 · 图书与兴趣社区';
    accountNav.innerHTML = signedIn()
      ? `<a class="account-name" href="#/me" title="${e(nameOf(session.user))}的个人记录">${e(nameOf(session.user))}</a><button class="text-button quiet" type="button" data-action="logout">退出</button>`
      : `<a href="${loginHref()}">登录</a><a class="button small" href="${href('register', {next:afterLoginTarget()})}">注册</a>`;
    const {path} = route();
    const current = path.startsWith('works') ? 'works' : path.startsWith('lists') ? 'lists' : path.startsWith('users') || path === 'people' ? 'people' : path;
    document.querySelectorAll('[data-nav]').forEach(link => {
      if (link.dataset.nav === 'works') link.textContent = '作品';
      link.classList.toggle('active', link.dataset.nav === current);
      if (link.dataset.nav === current) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
    });
  }
  function paint(html, id, title) {
    if (id !== renderId) return false;
    main.innerHTML = html;
    main.setAttribute('aria-busy', 'false');
    document.title = `${title || '作品'} · 新豆瓣`;
    return true;
  }
  function heading(title, description = '', action = '', eyebrow = 'DISCOVER & SHARE') {
    return `<div class="page-heading"><div><p class="eyebrow">${e(eyebrow)}</p><h1>${e(title)}</h1>${description ? `<p class="lead">${e(description)}</p>` : ''}</div>${action}</div>`;
  }
  function empty(title, description, button = '') {
    return `<div class="empty"><h3>${e(title)}</h3><p>${e(description)}</p>${button ? `<div class="button-row">${button}</div>` : ''}</div>`;
  }
  function gate(title, description) {
    return heading(title) + empty('登录后继续', description, `<a class="button" href="${loginHref()}">去登录</a><a class="button secondary" href="${href('register', {next:location.hash})}">注册账号</a>`);
  }
  function recoverPage(data,token,key='page') {
    const last=Math.max(1,data.pages);
    if(token!==renderId) return true;
    if(data.page<=last) return false;
    const {path,params}=route();
    params.set(key,last);
    activeHash=href(path,Object.fromEntries(params));
    history.replaceState(history.state,'',activeHash);
    loadRoute({moveFocus:true});
    return true;
  }
  function pagination(data, path, params = {}, key = 'page') {
    const pages = number(data?.pages);
    const page = number(data?.page) || 1;
    if (pages < 2) return '';
    return `<nav class="pagination" aria-label="分页">${page > 1 ? `<a class="button secondary small" href="${href(path, {...params, [key]:page-1})}">上一页</a>` : ''}<span class="page-info">第 ${page} / ${pages} 页 · 共 ${number(data.total)} 条</span>${page < pages ? `<a class="button secondary small" href="${href(path, {...params, [key]:page+1})}">下一页</a>` : ''}</nav>`;
  }
  function swatch(value, size) {
    let hash = 0;
    for (const ch of String(value)) hash = (31 * hash + ch.codePointAt(0)) >>> 0;
    return hash % size;
  }
  function readingArt() {
    return `<svg class="reading-art" viewBox="0 0 340 136" aria-hidden="true" focusable="false">
      <circle cx="193" cy="76" r="65" fill="#ffd37f"/>
      <path fill="#eac082" opacity=".48" d="M26 119q106-10 263-5 36 2 21 7-55 10-230 4Z"/>
      <g stroke="#226156" stroke-width="2.4" fill="none"><path d="M104 106Q53 71 58 25m35 71Q84 71 94 53m-14 31Q62 70 35 68"/></g>
      <path fill="#368878" d="M60 45Q35 30 48 10q17 11 12 35m4 13q0-27 21-28 1 20-21 28m6 13Q37 66 32 44q26 1 38 27m18 10q0-31 22-36-1 17-22 36M58 74q-30 19-42-8 22-6 42 8"/>
      <g stroke-linejoin="round" stroke-linecap="round">
        <rect x="72" y="94" width="155" height="24" rx="5" fill="#174f4a"/>
        <path d="M219 98h-89q-9 9 0 16h89q-5-8 0-16" fill="#fff8dc"/>
        <path d="M143 103h73m-58 6h58" stroke="#d8b884"/>
        <path d="M85 99v14m5-14v14m18-14v14" stroke="#ffc367" stroke-width="2"/>
        <g transform="rotate(3 154 80)">
          <rect x="92" y="74" width="141" height="20" rx="4" fill="#4b6199"/>
          <path d="M97 77q3 7 0 14h90q6-7 0-14Z" fill="#ffefd0"/>
          <path d="M99 82h77m-78 5h52" stroke="#cda67e"/>
          <path d="M161 82v20l6-5 6 5V82Z" fill="#e34d36"/>
          <path d="M213 78v12m6-12v12" stroke="#fff4c9" stroke-width="2"/>
        </g>
        <g transform="rotate(-7 160 58)">
          <rect x="77" y="48" width="135" height="23" rx="5" fill="#df603e"/>
          <path d="M207 52h-84q-8 8 0 15h84q-4-7 0-15" fill="#fff8db"/>
          <path d="M129 57h76m-58 5h58" stroke="#c9a376"/>
          <path d="M89 53v13m5-13v13m12-9h4" stroke="#ffcf7b" stroke-width="2"/>
        </g>
        <path d="M283 78q30-12 24 10-5 13-24 14" stroke="#ad482d" stroke-width="6" fill="none"/>
        <path d="M231 70h61q-1 46-22 48h-17q-18-1-22-48" fill="#ea7148"/>
        <ellipse cx="261.5" cy="70" rx="30" ry="6" fill="#fff3d1"/>
        <ellipse cx="261.5" cy="71" rx="25" ry="3.6" fill="#71362a"/>
        <path d="M235 86q27 8 53 0m-51 7q24 7 49 0" stroke="#ffcb90" stroke-width="2" fill="none"/>
        <path d="M254 55q7-9 0-17t0-17m12 36q8-8 1-15t0-14" stroke="#a16c46" opacity=".64" stroke-width="2" fill="none"/>
        <path d="M115 14v15m-7-7h14m179 20v10m-5-5h10" stroke="#bd5a30" stroke-width="2.5"/>
      </g>
    </svg>`;
  }
  function tagLinks(tags, path='works', params={}) {
    return `<div class="tags">${items(tags).map(tag => {
      const name = typeof tag === 'object' ? tag.name : tag;
      const id = typeof tag === 'object' ? tag.id : tag;
      return `<a class="tag" data-tag="${e(name)}" href="${href(path, {...params,tag:id})}">${e(name)}</a>`;
    }).join('')}</div>`;
  }
  function scoreText(work) {
    if (!number(work.rating_count)) return '<span class="no-rating">站内暂无评分</span>';
    return `<span class="local-score">站内 <strong>${Number(work.display_score ?? work.average_rating * 2).toFixed(1)}</strong> / 10 · ${number(work.rating_count)} 人评分</span>`;
  }
  function readingTools(work) {
    if (!signedIn()) return '';
    const status=work.my_status || '';
    const labels=statusLabels(work);
    return `<div class="reading-tools">
      <select data-status="${e(status)}" data-mark-id="${work.id}" data-kind="${e(work.kind)}" aria-label="《${e(work.title)}》${metaOf(work).activity}状态">
        <option value="">${status?'取消标记':'标记作品状态'}</option>
        ${Object.entries(labels).map(([key,name])=>`<option value="${key}" ${status===key?'selected':''}>${status===key?'✓ ':''}${name}</option>`).join('')}
      </select>
      <span class="mark-message visually-hidden" role="status"></span>
      <a href="${href('works/'+work.id,{edit:1})}" aria-label="《${e(work.title)}》${work.my_rating?'修改我的评分':'写评价'}">${work.my_rating?'我评 '+work.my_rating+' 星':'写评价'}</a>
      <button type="button" class="text-button" data-action="add-to-list" data-work-id="${work.id}" data-work-title="${e(work.title)}" aria-label="将《${e(work.title)}》加入豆列">＋ 豆列</button>
    </div>`;
  }
  document.addEventListener('change',async event=>{
    const select=event.target.closest('[data-mark-id]');
    if (!select || select.disabled) return;
    dismissToast();
    const status=select.value;
    const message=select.parentElement.querySelector('.mark-message');
    const labels=statusLabels({kind:select.dataset.kind});
    message.classList.add('visually-hidden');
    message.textContent='正在保存作品状态';
    select.disabled=true;
    try {
      const workPath='/api/works/'+select.dataset.markId;
      let saved;
      try {
        saved=await api(workPath+'/status',status ? {method:'PUT',body:{status}} : {method:'DELETE'});
      } catch(error) {
        if(!unknownWrite(error) || !select.isConnected) throw error;
        saved=await api(workPath);
      }
      if (!select.isConnected) return;
      select.value=select.dataset.status=saved.status||'';
      select.options[0].textContent=saved.status?'取消标记':'标记作品状态';
      for (const opt of Array.from(select.options).slice(1)) {
        opt.textContent=(opt.value===saved.status?'✓ ':'')+labels[opt.value];
      }
      if ((saved.status || '') !== status) {
        message.classList.remove('visually-hidden');
        message.textContent='未能确认这次标记，已显示当前状态。';
      } else {
        message.textContent=saved.status?'已标记为“'+labels[saved.status]+'”。':'已取消状态标记。';
      }
    } catch(error) {
      select.value=select.dataset.status;
      message.classList.remove('visually-hidden');
      message.textContent=error.message;
    } finally {
      select.disabled=false;
    }
  });
  // 卡片只截取原文的连续片段，详情页保留完整简介。
  function cardExcerpt(work) {
    const text = (work.summary || '').trim();
    const section = /(?:【内容简介】|(?:^|\s|★)内容简介(?=[\s：:]))[\s：:]*/.exec(text);
    if (section) {
      const body = text.slice(section.index + section[0].length);
      if (body) return body;
    }
    const divider = /—{4,}\s*/.exec(text);
    if (divider && divider.index < 160 && /奖|推荐|修订版/.test(text.slice(0, divider.index))) {
      const body = text.slice(divider.index + divider[0].length);
      if (body && !body.startsWith('【')) return body;
    }
    if (text.startsWith('★') && work.title) {
      const titleAt = text.indexOf('《' + work.title + '》');
      if (titleAt > 0 && text.slice(0, titleAt).includes('奖')) return text.slice(titleAt);
    }
    return text;
  }

  function workCard(work, index, ranking, filters) {
    const rank = ranking ? (number(work.rating_count)
      ? `<span class="ranking-number${index<3?' podium':''}" aria-label="榜单第 ${index+1} 名">${String(index+1).padStart(2,'0')}</span>`
      : '<span class="unranked">暂未上榜</span>') : '';
    return `<article class="card work-card">
      <div class="book-info">
        <div class="work-title-row"><h2><a href="${href('works/' + work.id)}">${e(work.title)}</a></h2>${rank}</div>
        <p class="card-meta">${workMetadata(work)}</p>
        ${tagLinks(work.tags,ranking?'ranking':'works',filters)}
      </div>
      <p class="card-summary">${e(cardExcerpt(work))}</p>
      <div class="card-bottom">${scoreText(work)}${work.source_rating != null ? `<span class="douban-score">豆瓣 <strong>${Number(work.source_rating).toFixed(1)}</strong> / 10</span>` : ''}</div>
      ${readingTools(work)}
    </article>`;
  }
  function listCard(list) {
    return `<article class="card list-card tone-${swatch(list.id,4)}"><div class="card-serial"> ${itemCount(number(list.item_count))}</div><h2><a href="${href('lists/' + list.id)}">${e(list.name)}</a></h2><p class="list-description">${e(list.description || '暂无简介')}</p><div class="card-bottom"><a href="${href('users/' + list.user_id)}">${e(list.nickname || list.username)}</a><span class="quiet">${date(list.created_at)}</span>${list.is_owner ? '<span class="badge">我的豆列</span>' : ''}</div></article>`;
  }
  function followButton(user) {
    if (user.is_self || (signedIn() && eq(user.id, session.user.id))) return '<span class="badge">我自己</span>';
    return `<button class="button ${user.is_following ? 'secondary' : ''} small" type="button" data-action="follow" data-user-id="${e(user.id)}" data-following="${user.is_following ? '1' : '0'}">${user.is_following ? '已关注 · 取消' : '关注'}</button>`;
  }
  function personCard(user) {
    return `<article class="card person-card"><a class="avatar tone-${swatch(user.id,4)}" href="${href('users/' + user.id)}" aria-label="查看${e(nameOf(user))}">${initial(user)}</a><div class="person-info"><h2><a href="${href('users/' + user.id)}">${e(nameOf(user))}</a></h2><p>@${e(user.username)} · ${number(user.following_count)} 关注 · ${number(user.follower_count)} 粉丝</p></div>${followButton(user)}</article>`;
  }
  function reviewCard(review, {showWork = false, own = false} = {}) {
    const mine = own || (signedIn() && eq(review.user_id, session.user.id));
    const editLink = showWork
      ? `href="${href('works/' + review.work_id, {edit:1})}"`
      : 'href="#my-review" data-action="focus-review"';
    return `<article class="review-card"><div class="review-head"><div class="review-person"><a class="avatar tone-${swatch(review.user_id,4)}" href="${href('users/' + review.user_id)}" aria-label="查看${e(review.nickname || review.username)}">${initial(review)}</a><div><a class="review-name" href="${href('users/' + review.user_id)}">${e(review.nickname || review.username)}</a>${showWork ? `<div class="small muted">评价了 <a href="${href('works/' + review.work_id)}">${e(review.work_title || '作品')}</a></div>` : ''}</div></div>${stars(review.rating)}</div><p class="review-body">${review.body ? e(review.body) : '<span class="muted">仅评分，未写短评。</span>'}</p><div class="review-footer"><time datetime="${e(review.updated_at || review.created_at)}">${date(review.updated_at || review.created_at, true)}${review.updated_at && review.created_at && review.updated_at !== review.created_at ? ' · 已修改' : ''}</time>${mine ? `${review.body ? `<span class="small muted">有用 ${number(review.like_count)}</span>` : ""}<a class="section-link" ${editLink}>修改评价</a>` : !review.body ? "" : `<button class="like-button${review.liked_by_me ? ' liked' : ''}" type="button" aria-pressed="${review.liked_by_me ? 'true' : 'false'}" data-action="like" data-review-id="${e(review.id)}" data-liked="${review.liked_by_me ? '1' : '0'}">${review.liked_by_me ? '已点赞' : '有用'} <span>${number(review.like_count)}</span></button>`}</div></article>`;
  }
  async function showWorks(id, params, ranking, restore) {
    const q = params.get('q') || '';
    const tag = params.get('tag') || '';
    const sort = ranking ? 'rating' : params.get('sort') || 'recent';
    let page = pageNumber(params);
    const kind = params.get('kind') || '';
    const locate = sort === 'rating' ? restore?.id : undefined;
    const data = await api('/api/works?' + queryString({q, tag, sort, page, kind, locate}));
    if(recoverPage(data,id)) return;
    if (locate && page !== data.page) {
      page = data.page;
      params.set('page',page);
      activeHash = href(ranking ? 'ranking' : 'works', Object.fromEntries(params));
      history.replaceState(history.state,'',activeHash);
    }
    const mixed = hasMedia(data.kinds);
    const title = ranking ? '站内高分榜' : '发现作品';
    const noRatings = ranking && page===1 && data.items.length && !data.items[0].rating_count;
    const description = ranking
      ? (noRatings ? mixed ? '为作品打分后，就能看到排名。' : '这些书还没有站内评分。给读过的书打分后，就能看到排名。' : '按本站用户的平均评分排序，满分 10 分。')
      : '按作品名称、品类和标签检索。';
    const filters = ranking ? {q,kind} : {q,sort,kind};
    const path = ranking ? 'ranking' : 'works';
    const tags = items(data.tags);
    const selectedTag = tags.find(t=>eq(t.id,tag));
    const missingTag = tag && !selectedTag ? `<option value="${e(tag)}" selected>当前范围无此标签</option>` : '';
    const categories = '<nav class="profile-tabs" aria-label="作品品类">' +
      [['','全部作品'], ...Object.entries(workKinds)]
        .map(([value,label])=>`<a data-catalog-kind="${value}" href="${href(path,{...filters,kind:value,tag:!value || selectedTag?.kinds?.includes(value) ? tag : ''})}" class="${value===kind?'active':''}" ${value===kind?'aria-current="page"':''}>${label}</a>`).join('') +
      '</nav>';
    const filter = `<section class="panel filter-panel" aria-label="检索作品">${categories}<form class="search-form" data-form="work-search" data-ranking="${ranking ? '1' : '0'}"><input type="hidden" name="kind" value="${e(kind)}"><div class="field"><label for="work-query">${"作品名称"}</label><input id="work-query" name="q" type="search" placeholder="搜索图书、电影或音乐" value="${e(q)}" data-limit="200"></div><div class="field tag-field"><label for="work-tag">标签</label><select id="work-tag" name="tag"><option value="">全部标签</option>${missingTag}${tags.map(t => `<option value="${e(t.id)}" data-kinds="${e((t.kinds || []).join(','))}" ${eq(t.id,tag) ? 'selected' : ''}>${e(t.name)}</option>`).join('')}</select></div>${ranking ? '' : `<div class="field sort-field"><label for="work-sort">排序</label><select id="work-sort" name="sort"><option value="recent" ${sort==='recent'?'selected':''}>${mixed?"年份 ↓":"出版年份 ↓"}</option><option value="title" ${sort==='title'?'selected':''}>${mixed?"作品名称":"书名"}</option><option value="rating" ${sort==='rating'?'selected':''}>站内评分</option></select></div>`}<button class="button" type="submit"><svg width="17" height="17" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24" aria-hidden="true"><circle cx="10" cy="10" r="7"/><path d="m15 15 6 6" stroke-linecap="round"/></svg>搜索</button></form>${q || tag ? `<p class="current-filter"><span>正在筛选${q ? `「${e(q)}」` : ''}${tag ? ` · ${e(selectedTag?.name || '所选标签')}` : ''}</span><a href="${href(path,{sort:filters.sort,kind})}">清除筛选</a></p>` : ''}</section>`;
    const catalog = `<div class="catalog-head${ranking?' ranked':''}"><div class="catalog-title"><div><h1>${e(title)}</h1><p class="lead">${e(description)}</p></div>${readingArt()}</div>${filter}</div>`;
    paint(catalog + `<p class="count-line">共 ${number(data.total)} ${mixed?"部作品":"本图书"}${ranking && !noRatings && data.items.some(w=>!w.rating_count) ? ' · 暂无站内评分的作品不参与排名' : ''}</p>` + (data.items.length ? `<div class="grid">${data.items.map((w,i)=>workCard(w,(page-1)*number(data.per_page)+i,ranking,filters)).join('')}</div>` : empty(kind && !items(data.kinds).includes(kind) ? '暂未收录'+workKinds[kind] : '没有找到符合条件的作品', kind && !items(data.kinds).includes(kind) ? '' : '可以换个关键词或清除筛选再试试。', `<a class="button secondary" href="${href(path)}">查看全部作品</a>`)) + pagination(data,path,{...filters,tag}), id, title);
  }
  main.addEventListener('click',event=>{
    const choice=event.target.closest('a[data-catalog-kind]');
    if(!choice || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)return;
    const form=main.querySelector('form[data-form="work-search"]');
    if(!form)return;
    event.preventDefault();
    checkLength(form.elements.q);
    if(!form.reportValidity())return;
    const values=Object.fromEntries(new FormData(form));
    const kind=choice.dataset.catalogKind;
    const available=form.elements.tag.selectedOptions[0]?.dataset.kinds?.split(',') || [];
    location.hash=href(form.dataset.ranking==='1'?'ranking':'works',{
      q:values.q.trim(),sort:values.sort,kind,tag:!kind || available.includes(kind) ? values.tag : ''
    });
  });
  function reviewLink(id, rating) {
    return href('works/'+id, {review_page:1, rating});
  }
  function distribution(work, selected) {
    const total=number(work.rating_count);
    const rows=[5,4,3,2,1].map(star=>{
      const count=number(work.star_counts?.[star]);
      const label=star+' 星，'+count+' 人';
      const content=`<span>${star} 星</span>
        <span class="star-track" aria-hidden="true"><span class="star-fill" style="width:${total ? count/total*100 : 0}%"></span></span>
        <span class="star-count">${count} 人</span>`;
      if (!count) return `<div class="star-row muted">${content}</div>`;
      return `<a class="star-row" href="${reviewLink(work.id,star)}"
        aria-label="查看 ${label}的评价" ${eq(star,selected)?'aria-current="true"':''}>${content}</a>`;
    }).join('');
    return `<div class="star-distribution" aria-label="站内星级分布">
      <div class="distribution-title"><strong>站内星级分布</strong><span>${total?'按星级查看评价':'暂无评分'}</span></div>${rows}</div>`;
  }
  function recordLoginHref(work, target) {
    const params = Object.fromEntries(route().params);
    return href('login', {next:href('works/'+work.id,{...params,edit:target})});
  }
  function reviewSection(work, reviews, rating, ownReview) {
    const count=number(work.rating_count);
    const choices=[5,4,3,2,1].filter(s=>work.star_counts?.[s] || eq(s,rating));
    const filters=rating || choices.length>1 ? `<nav class="mark-filter review-filter" aria-label="按星级筛选评价">
      ${['',...choices].map(star=>`<a href="${reviewLink(work.id,star)}" ${eq(rating,star)?'aria-current="true"':''}>${star?star+' 星':'全部'} <span>${star?number(work.star_counts[star]):count}</span></a>`).join('')}
    </nav>` : '';
    const cards=reviews.items.length ? reviews.items.map(r=>reviewCard(r)).join('') :
      rating ? empty('暂时没有 '+rating+' 星评价','可以切换星级，或查看全部评价。') :
        empty('还没有站内评价','可以留下第一条评价。');
    return `<section class="section panel" id="reviews" tabindex="-1" aria-label="站内用户评价">
      <div class="section-heading"><h2>站内用户评价 <span class="inline-count">${rating ? rating+' 星 · ' : ''}${reviews.total} 条</span></h2>
      ${signedIn() ? `<a class="section-link" href="#my-review" data-action="focus-review">${ownReview?'编辑我的评价':'写我的评价'}</a>` : `<a class="section-link" href="${recordLoginHref(work,'1')}">登录后写评价</a>`}</div>
      ${filters}${cards}${pagination(reviews,'works/'+work.id,{rating},'review_page')}</section>`;
  }
  function scorePanel(work, selected) {
    const count = number(work.rating_count);
    return `<section class="panel score-panel" id="scores"><h2>用户评分</h2><div class="score-pair"><div><div class="score-label">站内评分</div><div class="score-value">${count ? Number(work.display_score ?? work.average_rating * 2).toFixed(1) : '—'}<small> / 10 分</small></div><div class="tiny muted">${count} 人评分</div></div><div><div class="score-label">豆瓣评分</div><div class="score-value source-score">${work.source_rating != null ? Number(work.source_rating).toFixed(1) : '—'}<small> / 10 分</small></div><div class="tiny muted">${number(work.source_rating_count).toLocaleString('zh-CN')} 人评价</div></div></div>${distribution(work,selected)}<p class="tiny muted">豆瓣评分不计入站内均分。</p></section>`;
  }
  function personalPanel(work, ownReview, status) {
    const names=statusLabels(work);
    if (!signedIn()) return `<section class="panel personal-panel" id="my-review"><h2>${metaOf(work).record}</h2><p class="small muted">登录后可标记作品状态、评分、写短评和加入豆列。</p><a class="button full" href="${recordLoginHref(work,'status')}">登录后记录</a></section>`;
    const draft = reviewDrafts.get(String(work.id));
    const currentRating = draft ? draft.rating : ownReview?.rating;
    const body = draft ? draft.body : ownReview?.body || '';
    return `<section class="panel personal-panel" id="my-review"><h2>${'我的'+metaOf(work).activity+'记录'}</h2><p class="small muted" id="reading-state" aria-live="polite">当前：${status ? names[status] : '还未标记'}</p><div class="status-controls" aria-label="${metaOf(work).activity}状态">${Object.entries(names).map(([value,label])=>`<button class="button secondary${status===value?' selected':''}" type="button" aria-pressed="${status===value?'true':'false'}" data-action="status" data-work-id="${work.id}" data-status="${value}">${label}</button>`).join('')}</div><button class="text-button small quiet" type="button" data-action="status" data-work-id="${work.id}" data-status="" ${status?'':'hidden'}>取消标记</button><hr style="border:0;border-top:1px solid var(--line);margin:1rem 0"><form data-form="review" data-work-id="${work.id}"><fieldset class="rating-choices"><legend>我的评分 <span class="quiet small">（必选）</span></legend><div class="rating-options">${[1,2,3,4,5].map(n=>`<label><input type="radio" name="rating" value="${n}" ${eq(currentRating,n)?'checked':''} required><span>${n} 星</span></label>`).join('')}</div></fieldset><div class="field"><label for="review-body">短评 <span class="quiet small">（选填）</span></label><textarea id="review-body" name="body" data-limit="1000" rows="5" placeholder="这部作品给你留下了什么印象？"></textarea><span class="help writing-help">可以只打分<span class="counter">${Array.from(body).length} / 1000</span></span></div><div class="form-error" role="alert"></div><button class="button full" type="submit">${ownReview ? '保存修改' : '发表评价'}</button><button type="button" class="text-button small" data-action="discard-draft" hidden>${ownReview ? '撤销修改' : '放弃草稿'}</button>${ownReview ? `<button class="text-button danger small" style="margin-top:.65rem" type="button" data-action="delete-review" data-work-id="${work.id}">删除我的评分与短评</button>` : ''}</form><hr style="border:0;border-top:1px solid var(--line);margin:1rem 0"><button class="button secondary full" type="button" data-action="add-to-list" data-work-id="${work.id}" data-work-title="${e(work.title)}">＋ 加入我的豆列</button></section>`;
  }
  function bookSummary(summary) {
    const text=summary||'暂无简介。';
    const chars=Array.from(text);
    if(chars.length<=450)return `<div class="summary-block"><h2>内容简介</h2><p class="prose">${e(text)}</p></div>`;
    return `<div class="summary-block"><h2>内容简介</h2><p class="prose" id="summary-preview">${e(chars.slice(0,360).join(''))}…</p><p class="prose" id="summary-full" hidden>${e(text)}</p><button class="text-button small" type="button" data-action="toggle-summary" aria-expanded="false" aria-controls="summary-full">展开完整简介</button></div>`;
  }
  function jumpToSection(section) {
    section.tabIndex=-1;
    section.focus({preventScroll:true});
    const top=window.scrollY+section.getBoundingClientRect().top-document.querySelector('.site-header').offsetHeight-12;
    window.scrollTo({top,behavior:'instant'});
  }
  function focusReview() {
    const panel=document.getElementById('my-review');
    const input=document.getElementById('review-body');
    if(!panel||!input)return;
    input.focus({preventScroll:true});
    const header=document.querySelector('.site-header').getBoundingClientRect().height;
    const top=panel.getBoundingClientRect().top-header-18;
    const box=input.getBoundingClientRect();
    const fitInput=Math.min(box.top-header-8,box.bottom-window.innerHeight+12);
    window.scrollBy({top:Math.max(top,fitInput),behavior:'instant'});
  }
  function reviewFilter(params) {
    const rating = params.get('rating');
    return {review_page:pageNumber(params,'review_page'), rating:/^[1-5]$/.test(rating) ? rating : ''};
  }
  async function showWorkDetail(id, params, token, loadedDetail) {
    const filter = reviewFilter(params);
    const data = loadedDetail ?? await api('/api/works/'+id+'?'+queryString(filter));
    const {rating} = filter;
    const reviews = data.reviews;
    if (recoverPage(reviews,token,'review_page')) return;
    const work = data.work;
    if (token !== renderId) return;
    currentDetail = data;
    const sourceComments = items(data.source_comments);
    const hasReviewExcerpt = sourceComments.some(comment=>/^https:\/\/movie\.douban\.com\/review\/\d+\/$/.test(comment.source_url));
    const back = bookOrigin?.id===id ? bookOrigin : {hash:'#/works',name:isMixed()?'作品列表':'图书列表'};
    const content = `<div class="breadcrumb"><a href="${e(back.hash)}">← 返回${e(back.name)}</a><span>/</span><span>${e(work.title)}</span></div><div class="detail-layout"><div><article class="panel detail-intro"><div class="book-info detail-heading"><h1>${e(work.title)}</h1><p class="director">${workMetadata(work)}</p>${tagLinks(work.tags)}</div>
      <nav class="book-shortcuts" aria-label="${metaOf(work).label}详情导航">
        <button type="button" data-action="jump" data-section="scores">看评分</button>
        <button type="button" data-action="jump" data-section="my-review">${signedIn()?'标记与评价':metaOf(work).record}</button>
        <button type="button" data-action="jump" data-section="reviews">站内评价</button>
        <button type="button" data-action="jump" data-section="douban-comments">${hasReviewExcerpt?'豆瓣影评':'豆瓣短评'}</button>
      </nav>${bookSummary(work.summary)}<p class="small source-link"><a href="${safeSource(work.source_url)}" target="_blank" rel="noopener noreferrer">豆瓣原条目 ↗</a></p></article>${reviewSection(work,reviews,rating,data.own_review)}<section class="section panel source-excerpts" id="douban-comments" aria-labelledby="douban-comments-heading"><div class="section-heading"><h2 id="douban-comments-heading">${hasReviewExcerpt?'豆瓣影评摘述':'豆瓣短评摘录'}</h2><span class="badge source-tag">来源内容</span></div><p class="small muted">${hasReviewExcerpt?'下列内容根据公开影评整理，附原文链接，不计入站内评分和点赞。':'以下为采集时的公开短评，保留来源，不计入站内评分和点赞。'}</p>${sourceComments.length ? sourceComments.map(c=>`<article class="source-comment"><p>${e(c.body)}</p><div class="source-meta">${e(c.author || '豆瓣用户')}${c.rating ? ` · ${stars(c.rating)}` : ''}${c.published_at ? ` · ${date(c.published_at)}` : ''}${c.source_url ? ` · <a href="${safeSource(c.source_url)}" target="_blank" rel="noopener noreferrer">${/\/subject\//.test(c.source_url)?'来源页':'原文'} ↗</a>` : ''}</div></article>`).join('') : '<p class="small muted">暂无豆瓣短评。</p>'}</section></div><aside class="detail-sidebar">${scorePanel(work,rating)}${personalPanel(work,data.own_review,data.status)}</aside></div>`;
    if (paint(content,token,work.title)) {
      const form = main.querySelector('form[data-form="review"]');
      if (form) {restoreReview(form, data.own_review);updateDiscard(form);checkLength(form.elements.body);}
      if (pendingReviews.has(String(work.id))) lockReview(true);
      if(params.get('edit')==='status') jumpToSection(document.getElementById('my-review'));
      else if(params.get('edit'))setTimeout(()=>{if(token===renderId)focusReview();},0);
      else if(params.has('review_page') || rating) {
        jumpToSection(main.querySelector('#reviews'));
      }
    }
  }
  main.addEventListener('click',event=>{
    const link=event.target.closest('a.star-row');
    if(!link || link.hash!==location.hash || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    jumpToSection(main.querySelector('#reviews'));
  });
  function safeSource(url) {
    try {const parsed=new URL(url); return parsed.protocol==='https:' || parsed.protocol==='http:' ? e(parsed.href) : '#';} catch (_) {return '#';}
  }
  // 只记录本标签页进入详情的实际来源，避免跨账号恢复个人页面。
  function rememberListOrigin(previous, next) {
    const id=/^#\/lists\/(\d+)(?:\?|$)/.exec(next)?.[1];
    if (!id || history.state?.doubanListOrigin?.id===id) return;
    const [path,query]=previous.split('?');
    const params=new URLSearchParams(query);
    const profile=path==='#/me' || /^#\/users\/\d+$/.test(path);
    let origin;
    if (path==='#/lists' || (profile && params.get('tab')==='lists')) {
      origin={id,hash:previous,profile,userId:session.user?.id};
    } else if (bookOrigin?.hash===next && path==='#/works/'+bookOrigin.id) {
      origin=bookOrigin.listOrigin;
    }
    if (origin) history.replaceState({...history.state,doubanListOrigin:origin},'');
  }
  function bookOriginName(path) {
    return path==='#/works' ? (isMixed()?'作品列表':'图书列表') : path==='#/ranking' ? '高分榜' :
      /^#\/lists\/\d+$/.test(path) ? '豆列详情' : path==='#/me' ? '我的记录' :
      /^#\/users\/\d+$/.test(path) ? '用户主页' : path==='#/feed' ? '关注动态' : '';
  }
  function rememberBookOrigin(previous, next) {
    const id = /^#\/works\/(\d+)(?:\?|$)/.exec(next)?.[1];
    if (!id) return;
    const saved=history.state?.doubanBookOrigin;
    if (saved?.id===id && typeof saved.hash==='string' && Number.isFinite(saved.y)) {
      const path=saved.hash.split('?')[0];
      const name=bookOriginName(path);
      const personal=path==='#/me' || path==='#/feed';
      if (name && (!personal || (signedIn() && saved.userId===session.user.id))) {
        const nested=saved.listOrigin;
        const allowed=nested && path==='#/lists/'+nested.id && canReturnToListSource(nested,nested.id);
        bookOrigin={...saved,name,listOrigin:allowed ? nested : null};
        return;
      }
    }
    const from = previous.split('?')[0];
    const name = bookOriginName(from);
    if (name) bookOrigin={id,name,hash:previous,y:window.scrollY,userId:session.user?.id,
      listOrigin:from.startsWith('#/lists/') ? listOrigin : null};
    else if (bookOrigin?.id!==id) bookOrigin=null;
    if(bookOrigin) history.replaceState({...history.state,doubanBookOrigin:bookOrigin},'');
  }
  function canReturnToListSource(origin,id) {
    if (origin?.id!==id || !/^#\/(?:lists|me|users\/\d+)(?:\?|$)/.test(origin.hash)) return false;
    const [path,query]=origin.hash.split('?');
    const personal=path==='#/me' || new URLSearchParams(query).get('owner')==='me';
    return !personal || (signedIn() && origin.userId===session.user.id);
  }
  function authPage(token, register, params) {
    const next = params.get('next') || '#/works';
    if (signedIn()) {
      paint(empty('你已经登录', `当前账号：${nameOf(session.user)}`, `<a class="button" href="#/me">查看我的记录</a><a class="button secondary" href="#/works">浏览作品</a>`),token,'已登录');
      return;
    }
    paint(`<section class="panel auth-panel"><p class="eyebrow">YOUR ACCOUNT</p><h1>${register?'创建账号':'欢迎回来'}</h1><p class="lead">${register?'注册后可记录作品状态、写短评和创建豆列。':'登录后可继续查看和更新你的记录。'}</p><form data-form="${register?'register':'login'}" data-next="${e(next)}"><div class="field"><label for="username">用户名</label><input id="username" name="username" autocomplete="username" autocapitalize="none" autocorrect="off" spellcheck="false" required minlength="3" data-limit="32" pattern="[A-Za-z0-9_]{3,32}" ${register?'placeholder="3–32 位英文字母、数字或下划线"':''}><span class="help">用户名区分大小写。</span></div>${register?'<div class="field"><label for="nickname">昵称</label><input id="nickname" name="nickname" required data-limit="40" autocomplete="nickname" placeholder="大家怎么称呼你"></div>':''}<div class="field"><label for="password">密码</label><input id="password" name="password" type="password" required data-min="${register?8:1}" data-limit="128" autocomplete="${register?'new-password':'current-password'}">${register?'<span class="help">8–128 个字符。</span>':''}</div><div class="form-error" role="alert"></div><button class="button full" type="submit">${register?'注册并登录':'登录'}</button></form><p class="auth-note">${register?'已有账号？':'还没有账号？'} <a href="${href(register?'login':'register',{next})}">${register?'去登录':'创建账号'}</a></p></section>`,token,register?'注册':'登录');
  }
  async function showLists(token, params) {
    const mine=params.get('owner')==='me';
    if (mine && !signedIn()) return paint(gate('我的豆列','登录后可查看和管理自己创建的豆列。'),token,'我的豆列');
    const page=pageNumber(params);
    const data=await api('/api/lists?'+queryString({owner:mine?'me':'',page}));
    if(recoverPage(data,token)) return;
    const action=signedIn()?'<button class="button" type="button" data-action="new-list">＋ 创建豆列</button>':`<a class="button" href="${loginHref()}">登录后创建豆列</a>`;
    const tabs=`<nav class="profile-tabs" aria-label="豆列范围"><a class="${!mine?'active':''}" href="#/lists">大家的豆列</a><a class="${mine?'active':''}" href="${href('lists',{owner:'me'})}">我的豆列</a></nav>`;
    paint(heading(mine?'我的豆列':'全部豆列','浏览用户整理的主题豆列。',action,'COLLECTIONS')+tabs+`<p class="count-line">共 ${number(data.total)} 个豆列</p>`+(data.items.length?`<div class="grid list-grid">${data.items.map(listCard).join('')}</div>`:empty(mine?'还没有创建豆列':'还没有人创建豆列',mine?'可以创建一个主题豆列，再从作品详情页加入作品。':'创建一个豆列，分享你想推荐的作品。',signedIn()?'<button class="button secondary" type="button" data-action="new-list">创建第一个豆列</button>':''))+pagination(data,'lists',{owner:mine?'me':''}),token,mine?'我的豆列':'豆列');
  }
  function listEntry(item, listId, mine) {
    const book=item.work;
    const remove=mine ? `<button class="text-button small" type="button" data-action="remove-item"
      data-work-title="${e(book.title)}" data-list-id="${listId}" data-work-id="${book.id}">移出豆列</button>` : '';
    return `<article class="list-item" data-entry="${book.id}">
      <div class="book-info">
        <h2><a href="${href('works/'+book.id)}">${e(book.title)}</a></h2>
        <p class="card-meta">${workMetadata(book)}</p>
        ${tagLinks(book.tags)}
      </div>
      <div class="list-item-side">${scoreText(book)}${remove}</div>
      <div class="list-note"><span>推荐语</span><p class="recommendation">${e(item.recommendation)}</p></div>
    </article>`;
  }
  async function showListDetail(id,token) {
    const data=await api('/api/lists/'+id);
    renderListDetail(id,token,data);
  }
  function renderListDetail(id,token,data) {
    const list=data.list;
    const origin=history.state?.doubanListOrigin;
    const canReturn=canReturnToListSource(origin,id);
    if (token===renderId) listOrigin=canReturn ? origin : null;
    const returnTo=canReturn ? e(origin.hash) : '#/lists';
    const returnLabel=canReturn && origin.profile ? '返回个人主页' : '返回豆列';
    const mine=list.is_owner || (signedIn()&&eq(list.user_id,session.user.id));
    const workLabel=isMixed()?'作品':'图书';
    const action=mine?`<div class="button-row"><button class="button" type="button" id="pick-book">＋ 添加${workLabel}</button><button class="text-button danger small" type="button" data-action="delete-list" data-list-id="${id}" data-list-name="${e(list.name)}">删除豆列</button></div>`:'';
    const entry=data.items.length?`<section class="panel list-entries">${data.items.map(item=>listEntry(item,id,mine)).join('')}</section>`:empty('豆列还没有'+workLabel,mine?`点击“添加${workLabel}”，选好后填写推荐语。`:`豆列主人还没有加入${workLabel}。`,mine?'':`<a class="button secondary" href="#/works">浏览${workLabel}</a>`);
    paint(`<div class="breadcrumb"><a href="${returnTo}">← ${returnLabel}</a></div>`+heading(list.name,list.description,action,'COLLECTION')+`<p class="count-line">由 <a href="${href('users/'+list.user_id)}">${e(list.nickname||list.username)}</a> 创建 · ${date(list.created_at)} · ${itemCount(data.items.length)}</p>`+entry,token,list.name);
    const bookId=route().params.get('book');
    if(token===renderId && /^[0-9]+$/.test(bookId)) {
      const entry=main.querySelector('[data-entry="'+bookId+'"]');
      if(entry) jumpToSection(entry);
    }
    if (mine && token===renderId) {
      const button=main.querySelector('#pick-book');
      button.addEventListener('click',async ()=>{
        button.disabled=true;
        try {
          // 另一个页面可能已添加或移出作品。
          const latest=await api('/api/lists/'+id);
          if(token!==renderId || !button.isConnected || dialog.open) return;
          const changed=latest.items.length!==data.items.length || latest.items.some((item,i)=>
            !eq(item.work.id,data.items[i].work.id) || item.recommendation!==data.items[i].recommendation);
          if(changed || !latest.list.is_owner) renderListDetail(id,token,latest);
          if(!latest.list.is_owner) return;
          const trigger=main.querySelector('#pick-book');
          trigger.disabled=false;
          trigger.focus({preventScroll:true});
          pickBook(list.id,list.name,new Set(latest.items.map(item=>item.work.id)));
        } catch(error) {
          if(token!==renderId || !button.isConnected) return;
          if(error.status===404) location.hash=href('lists',{owner:'me'});
          toast(error.message,true);
        } finally {
          button.disabled=false;
        }
      });
    }
  }
  async function showPeople(token,params) {
    const q=params.get('q')||'';
    const data=await api('/api/users?'+queryString({q,page:pageNumber(params)}));
    if(recoverPage(data,token)) return;
    const form=`<section class="panel filter-panel"><form class="search-form" data-form="people-search"><div class="field"><label for="people-query">用户名或昵称</label><input id="people-query" name="q" type="search" data-limit="100" value="${e(q)}" placeholder="找找感兴趣的用户"></div><button class="button" type="submit">查找</button></form>${q?'<p class="current-filter"><a href="#/people">清除搜索</a></p>':''}</section>`;
    paint(heading('查找用户','看看他们评价过哪些作品，关注你感兴趣的用户。','','COMMUNITY')+form+`<p class="count-line">共 ${number(data.total)} 位用户</p>`+(data.items.length?`<div class="grid people-grid">${data.items.map(personCard).join('')}</div>`:empty('没有找到这位用户','可以换个用户名或昵称再试试。'))+pagination(data,'people',{q}),token,'用户');
  }
  async function showProfile(userId,token,params,me=false) {
    const mixed=isMixed();
    const workLabel=mixed?'作品':'图书';
    const statusNames=mixed?mixedStatusNames:kindMeta.book.statuses;
    if(me&&!signedIn()) return paint(gate('我的记录','登录后查看自己的状态、评价与豆列。'),token,'我的记录');
    const actualId=me?session.user.id:userId;
    const tab=params.get('tab')||'reviews';
    const page=pageNumber(params);
    const data=await api('/api/users/'+actualId);
    const user=data.user;
    const base=me?'me':'users/'+actualId;
    let body='';
    if(tab==='following'||tab==='followers') {
      const records=await api(`/api/users/${actualId}/${tab}?page=${page}`);
      if(recoverPage(records,token)) return;
      body=records.items.length?`<div class="grid people-grid">${records.items.map(personCard).join('')}</div>`+pagination(records,base,{tab}):empty(tab==='following'?'还没有关注其他用户':'暂时还没有粉丝',tab==='following'?'从用户页找到兴趣相近的人，关注后就能看到他们的新评价。':'可以继续分享你的评分和短评。',tab==='following'?'<a class="button secondary" href="#/people">查找用户</a>':'');
    } else if(tab==='statuses') {
      const all=items(data.statuses);
      const filter=Object.hasOwn(statusNames,params.get('status'))?params.get('status'):'';
      const records=all.filter(item=>!filter || item.status===filter);
      const controls=`<nav class="mark-filter" aria-label="筛选${workLabel}标记">${Object.entries({'':'全部',...statusNames}).map(([key,label])=>
        `<a data-status="${e(key)}" href="${href(base,{tab:'statuses',status:key})}" ${filter===key?'aria-current="true"':''}>${label} ${all.filter(item=>!key||item.status===key).length}</a>`).join('')}</nav>`;
      body=records.length?`<div class="status-grid">${records.map(item=>`<article class="panel status-card"><div class="section-heading"><h3><a href="${href('works/'+item.work.id)}">${e(item.work.title)}</a></h3><span class="badge" data-status="${e(item.status)}">${e(statusLabels(item.work)[item.status]||item.status)}</span></div><p class="small muted">${workMetadata(item.work)}</p><p class="tiny muted">${date(item.updated_at)}</p></article>`).join('')}</div>`:empty('还没有标记'+workLabel,me?`打开${workLabel}详情即可标记作品状态。`:`这位用户还没有标记${workLabel}。`,me?`<a class="button secondary" href="#/works">浏览${workLabel}</a>`:'');
      if(all.length) body=controls+(records.length?body:empty(`暂无“${statusNames[filter]}”的${workLabel}`,'可以切换到其他状态。'));
    } else if(tab==='lists') {
      const records=items(data.lists);
      body=records.length?`<div class="grid list-grid">${records.map(listCard).join('')}</div>`:empty('还没有创建豆列',me?'可以创建一个主题豆列。':'这位用户还没有创建豆列。',me?'<button class="button secondary" type="button" data-action="new-list">创建豆列</button>':'');
    } else {
      const records=page===1&&data.reviews?data.reviews:await api(`/api/users/${actualId}/reviews?page=${page}`);
      if(recoverPage(records,token)) return;
      body=items(records).length?`<section class="panel">${items(records).map(r=>reviewCard(r,{showWork:true,own:me})).join('')}</section>`+pagination(records,base,{tab:'reviews'}):empty('还没有留下评价',me?'可以在作品详情里留下评分和短评。':'这位用户还没有发表评分和短评。',me?'<a class="button secondary" href="#/works">浏览作品</a>':'');
    }
    const tabs=[['reviews','评分与短评'],['statuses',mixed?'作品标记':'阅读标记'],['lists','豆列'],['following','关注'],['followers','粉丝']];
    const header=`<div class="page-heading"><div class="profile-heading"><span class="avatar tone-${swatch(user.id,4)}">${initial(user)}</span><div><p class="eyebrow">${me?'MY PROFILE':'USER PROFILE'}</p><h1>${e(nameOf(user))}</h1><p class="small muted">@${e(user.username)} · ${date(user.created_at)} 加入</p><div class="profile-stats"><a href="${href(base,{tab:'following'})}">${number(user.following_count)} 关注</a><a href="${href(base,{tab:'followers'})}">${number(user.follower_count)} 粉丝</a></div></div></div>${me?'<button class="button secondary" type="button" data-action="new-list">＋ 创建豆列</button>':followButton(user)}</div>`;
    paint(header+`<nav class="profile-tabs" aria-label="个人记录">${tabs.map(([value,label])=>`<a class="${(tab===value||(value==='reviews'&&!tabs.some(t=>t[0]===tab)))?'active':''}" href="${href(base,{tab:value})}">${label}</a>`).join('')}</nav>`+body,token,me?'我的记录':nameOf(user));
  }
  async function showFeed(token,params) {
    if(!signedIn()) return paint(gate('关注动态','登录并关注用户后，在这里看他们最近的评分与短评。'),token,'关注动态');
    const data=await api('/api/feed?page='+pageNumber(params));
    if(recoverPage(data,token)) return;
    paint(heading('关注动态','你关注的用户最近发表的评分和短评。',`<a class="button secondary" href="${href('users/'+session.user.id,{tab:'following'})}">我的关注</a>`,'FOLLOWING')+(data.items.length?`<section class="panel">${data.items.map(r=>reviewCard(r,{showWork:true})).join('')}</section>`+pagination(data,'feed'):empty('这里还没有新动态','关注一些兴趣相近的用户，他们发表的评分和短评会出现在这里。','<a class="button secondary" href="#/people">查找用户</a>')),token,'关注动态');
  }
  function savedVersion(review) {
    return review ? review.id+':'+review.updated_at : 'none';
  }
  function restoreReview(form, review) {
    form.dataset.owner=String(session.user.id);
    const draft = reviewDrafts.get(form.dataset.workId);
    form.elements.body.value = draft?.body ?? review?.body ?? '';
    form.dataset.version = savedVersion(review);
    if (!draft) return;
    if (eq(draft.rating,review?.rating || '') && draft.body === (review?.body || '')) {
      reviewDrafts.delete(form.dataset.workId);
      return;
    }
    hasUnsavedInput = true;
    if (draft.version === form.dataset.version) return;
    form.dataset.version = draft.version;
    const text=review?.body || '';
    const long=Array.from(text).length>72 || text.split('\n').length>3;
    const latest=review ? '已保存 '+review.rating+' 星'+(!text?'（无短评）':long?'':' · '+e(text)) : '这条评价已被删除。';
    const more=long ? '<details><summary>查看已保存的完整短评</summary><p>'+e(text)+'</p></details>' : '';
    form.insertAdjacentHTML('afterbegin',`<section class="review-conflict" role="alert" tabindex="-1">
      <strong>其他页面已更新评价</strong><p>${latest}</p>${more}
      <p>下方保留了你的草稿。继续编辑后，仍需手动保存。</p>
      <div class="button-row"><button type="button" class="button secondary small" data-action="use-saved">${review?'使用已保存的评价':'放弃草稿'}</button>
      <button type="button" class="button small" data-action="keep-draft">继续编辑草稿</button></div></section>`);
    lockReview(false);
  }
  function reviewInput(form) {
    return {rating:form.querySelector('[name="rating"]:checked')?.value || '', body:form.elements.body.value};
  }
  function saveReviewDraft() {
    const form=main.querySelector('form[data-form="review"]');
    if(form && hasUnsavedInput && eq(form.dataset.owner,session.user?.id) && eq(form.dataset.workId,currentDetail?.work.id)) reviewDrafts.set(form.dataset.workId,{...reviewInput(form),version:form.dataset.version});
  }
  function updateDiscard(form) {
    form.querySelector('[data-action="discard-draft"]').hidden =
      !hasUnsavedInput || !!form.querySelector('.review-conflict, .form-error button');
  }
  function lockReview(busy) {
    const form = main.querySelector('form[data-form="review"]');
    if (!form) return;
    updateDiscard(form);
    form.setAttribute('aria-busy', String(busy));
    form.querySelectorAll('button,fieldset,textarea').forEach(el => { el.disabled = busy; });
    if (form.querySelector('.review-conflict')) {
      form.querySelectorAll('[type="submit"],[data-action="delete-review"]').forEach(el => { el.disabled = true; });
    }
    main.querySelectorAll('[data-action="status"]').forEach(el => {
      el.disabled = busy || el.closest('.personal-panel').getAttribute('aria-busy')==='true';
    });
  }
  function finishReviewRequest(workId, request) {
    if (pendingReviews.get(workId) !== request) return;
    pendingReviews.delete(workId);
    if (eq(currentDetail?.work.id, workId)) lockReview(false);
  }
  async function checkReviewOutcome(workId, request) {
    const form = main.querySelector('form[data-form="review"]');
    const hash = location.hash;
    const stillHere = () => pendingReviews.get(workId) === request && form.isConnected && location.hash === hash;
    setFormError(form, '');
    toast('正在核对评价。');
    let detail;
    try {
      detail = await api('/api/works/'+workId+'?'+queryString(reviewFilter(route().params)));
    } catch {
      if (!stillHere()) return;
      const error = setFormError(form, '暂时无法核对评价。你可以继续编辑，恢复连接后再核对。');
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'text-button';
      retry.textContent = '重新核对评价';
      retry.addEventListener('click', async () => {
        if (pendingReviews.has(workId)) return;
        pendingReviews.set(workId, request);
        lockReview(true);
        try {
          await checkReviewOutcome(workId, request);
        } finally {
          finishReviewRequest(workId, request);
        }
      });
      error.append(document.createElement('br'), retry);

      finishReviewRequest(workId, request);
      retry.focus({preventScroll:true});
      return;
    }
    if (!stillHere()) return;
    const {body, initialInput} = request;
    const saved = detail.own_review;
    const confirmed = body ? saved?.rating === body.rating && saved.body === body.body.trim() : !saved;
    if (confirmed) {
      const input = reviewInput(form);
      if (input.rating === initialInput.rating && input.body === initialInput.body) {
        reviewDrafts.delete(workId);
        hasUnsavedInput = false;
      } else {
        // 核对成功后，从已确认的版本继续保存这期间新增的输入。
        form.dataset.version = savedVersion(saved);
        hasUnsavedInput = true;
      }
      toast(body ? '已核对，评价已保存。' : '已核对，评价已删除。');
    }
    await loadRoute({preserveScroll:true, loadedDetail:detail});
    if (pendingReviews.get(workId) !== request || !eq(currentDetail?.work.id, workId)) return;
    const currentForm = main.querySelector('form[data-form="review"]');
    if (!currentForm) return;
    const conflict = currentForm.querySelector('.review-conflict');
    if (conflict) conflict.focus();
    else if (!confirmed) setFormError(currentForm, body
      ? '暂未查到这次变更，已保留输入。可以再次提交。'
      : '暂未查到删除结果，可以再次删除。');
  }
  async function writeReview(workId, body) {
    const form = main.querySelector('form[data-form="review"]');
    if (!form || form.querySelector('.review-conflict') || pendingReviews.has(workId)) return;
    const request = {body, initialInput:reviewInput(form)};
    pendingReviews.set(workId, request);
    lockReview(true);
    try {
      await api('/api/works/'+workId+'/review', {
        method:body ? 'PUT':'DELETE', body, reviewVersion:form.dataset.version
      });
      if (pendingReviews.get(workId) !== request) return;
      reviewDrafts.delete(workId);
      if (!eq(currentDetail?.work.id, workId)) return;
      hasUnsavedInput = false;
      toast(body ? '评价已保存，站内评分已更新。' : '已删除你的评分与短评。');
      await loadRoute({preserveScroll:true});
    } catch (error) {
      if (!unknownWrite(error) && error.code !== 'review_changed') throw error;
      if (pendingReviews.get(workId) !== request || !eq(currentDetail?.work.id, workId)) return;
      if (unknownWrite(error)) {
        await checkReviewOutcome(workId, request);
        return;
      }
      await loadRoute({preserveScroll:true});
      if (pendingReviews.get(workId) !== request || !eq(currentDetail?.work.id, workId)) return;
      const currentForm = main.querySelector('form[data-form="review"]');
      if (!currentForm) return;
      const conflict = currentForm.querySelector('.review-conflict');
      if (conflict) conflict.focus();
      else toast('评价已在其他页面更新，已显示最新内容。');
    } finally {
      finishReviewRequest(workId, request);
    }
  }
  async function loadRoute({preserveScroll=false,restore=null,moveFocus=false,loadedDetail=null}={}) {
    listLookup?.abort();
    const token=++renderId;
    const oldY=window.scrollY;
    saveReviewDraft();
    hasUnsavedInput=false;
    currentDetail=null;
    renderAccount();
    main.setAttribute('aria-busy','true');
    main.innerHTML='<div class="loading" role="status">正在加载…</div>';
    if(!preserveScroll) window.scrollTo({top:0,behavior:'instant'});
    const {path,params}=route();
    try {
      if(path==='works'||path===''||path==='ranking') {
        await showWorks(token,params,path==='ranking',restore);
      } else if(/^works\/\d+$/.test(path)) await showWorkDetail(path.split('/')[1],params,token,loadedDetail);
      else if(path==='login'||path==='register') authPage(token,path==='register',params);
      else if(path==='lists') {
        await showLists(token,params);
      }
      else if(/^lists\/\d+$/.test(path)) await showListDetail(path.split('/')[1],token);
      else if(path==='people') await showPeople(token,params);
      else if(path==='me') await showProfile(null,token,params,true);
      else if(/^users\/\d+$/.test(path)) await showProfile(path.split('/')[1],token,params);
      else if(path==='feed') await showFeed(token,params);
      else paint(empty('没有找到这个页面','可以从作品列表重新开始。','<a class="button" href="#/works">回到作品列表</a>'),token,'页面不存在');
    } catch(error) {
      if(token!==renderId) return;
      if(error.status===401) paint(gate('需要重新登录','登录状态已失效，请登录后继续。'),token,'请登录');
      else paint(`<section class="panel"><h1>${error.status===404?'内容不存在':'暂时没有打开'}</h1><div class="error-box" role="alert">${e(error.message)}</div><div class="button-row">${error.status===404?'':'<button class="button" type="button" data-action="retry">重试</button>'}<a class="button secondary" href="#/works">浏览作品</a></div></section>`,token,'暂时无法打开');
    }
    if(token!==renderId)return;
    if(preserveScroll || restore) window.scrollTo({top:restore?.y ?? oldY,behavior:'instant'});
    const link=restore && main.querySelector('a[href="#/works/'+restore.id+'"]');
    if(link){
      link.focus({preventScroll:true});
      const rect=link.getBoundingClientRect();
      if(rect.top<document.querySelector('.site-header').getBoundingClientRect().bottom || rect.bottom>innerHeight)
        link.scrollIntoView({block:'center',behavior:'instant'});
    } else if(moveFocus && document.activeElement===document.body) {
      const heading=main.querySelector('h1') || main;
      heading.tabIndex=-1;
      heading.focus({preventScroll:true});
    }
  }
  function setFormError(form,message) {
    let el=form.querySelector('.form-error');
    if(!el){el=document.createElement('div');el.className='form-error';el.setAttribute('role','alert');form.prepend(el);}
    el.textContent=message;
    if(message) el.scrollIntoView({block:'nearest'});
    return el;
  }
  function openDialog(title,content,context) {
    listLookup?.abort();
    dismissToast();
    dialogContext=context;
    dialogBody.innerHTML=`<div class="dialog-heading"><h2 id="dialog-title">${e(title)}</h2><button class="dialog-close" type="button" aria-label="关闭" data-action="close-dialog">×</button></div>${content}`;
    if(!dialog.open) dialog.showModal();
    dialog.scrollTop=0;
    dialogBody.querySelector('input,select,textarea')?.focus();
  }
  function newListDialog(work=null,previous=null) {
    openDialog('创建豆列',`${work?`<p class="dialog-note">创建后可继续把《${e(work.title)}》加入豆列。</p>`:''}<form data-form="new-list"><div class="field"><label for="list-name">豆列名称</label><input id="list-name" name="name" required data-limit="80" placeholder="例如：周末慢慢读"></div><div class="field"><label for="list-description">简介 <span class="muted small">（选填）</span></label><textarea id="list-description" name="description" data-limit="1000" rows="3" placeholder="说说这个豆列的主题"></textarea></div><div class="form-error" role="alert"></div><div class="dialog-actions"><button class="button secondary" type="button" data-action="close-dialog">取消</button><button class="button" type="submit">创建豆列</button></div></form>`,{type:'new-list',work,previous});
  }
  function pickBook(listId, title, included) {
    const context={type:'pick-book',listId,page:renderId,included};
    const workLabel=isMixed()?'作品':'图书';
    openDialog('添加'+workLabel,`<p class="dialog-note">加入《${e(title)}》豆列</p>
      <form class="pick-search">
        <input type="search" aria-label="${isMixed()?'搜索作品':'搜索书名'}" data-limit="200" placeholder="${isMixed()?'输入作品名称':'输入书名关键词'}" autocomplete="off">
        <button class="button secondary small" type="submit">查找</button>
      </form>
      <div class="pick-result" aria-live="polite"></div>
      <div class="pick-pages"></div>
      <form data-form="pick-book" hidden>
        <div class="field"><label for="recommendation">推荐语</label>
          <textarea id="recommendation" name="recommendation" rows="3" data-limit="500" required placeholder="为什么推荐这部作品？"></textarea>
          <span class="help writing-help">推荐语必填<span class="counter">0 / 500</span></span>
        </div>
        <div class="form-error" role="alert"></div>
        <div class="dialog-actions"><button class="button secondary" type="button" data-back-to-books>重选${workLabel}</button>
        <button class="button" type="submit">加入豆列</button></div>
      </form>`,context);
    const search=dialogBody.querySelector('.pick-search');
    const input=search.querySelector('input');
    const result=dialogBody.querySelector('.pick-result');
    const pages=dialogBody.querySelector('.pick-pages');
    const form=dialogBody.querySelector('[data-form="pick-book"]');
    let timer, controller, books=[];
    function choose(book) {
      context.work=book;
      form.querySelector('[type="submit"]').disabled=false;
      dialog.scrollTop=0;
      search.hidden=pages.hidden=!!book;
      form.hidden=!book;
      if (book) {
        result.innerHTML=`<strong>《${e(book.title)}》</strong><div class="small muted">${workMetadata(book)}</div>`;
        form.elements.recommendation.focus();
      } else {
        form.reset();
        checkLength(form.elements.recommendation);
        setFormError(form,'');
        drawBooks();
        input.focus();
      }
    }
    function drawBooks(){
      result.innerHTML=books.length ? books.map((book,i)=>`<button class="pick-row" type="button" data-index="${i}" ${included.has(book.id)?'disabled':''}>
        <span><strong>${e(book.title)}</strong><small>${workMetadata(book)}</small></span>
        <span>${included.has(book.id)?'已加入':'选择'}</span></button>`).join('') : `<p class="muted small">没有找到匹配的${workLabel}，试试更短的关键词。</p>`;
      result.scrollTop=0;
      result.classList.toggle('scrollable',result.scrollHeight>result.clientHeight);
      result.onscroll=()=>result.classList.toggle('scrollable',result.scrollTop+result.clientHeight<result.scrollHeight-1);
    }
    function searchPage(page,delay=0){
      clearTimeout(timer);
      controller?.abort();
      if (!input.validity.valid) {
        result.textContent=input.validationMessage;
        pages.replaceChildren();
        result.classList.remove('scrollable');
        return;
      }
      controller=new AbortController();
      const signal=controller.signal;
      result.classList.remove('scrollable');
      result.textContent='正在查找…';
      pages.replaceChildren();
      timer=setTimeout(async()=>{
        if(!search.isConnected || !dialog.open) return;
        try {
          const data=await api('/api/works?'+queryString({q:input.value.trim(),page}),{signal});
          if(signal.aborted || !search.isConnected) return;
          books=data.items;
          drawBooks();
          if(data.pages>1) pages.innerHTML=`<button class="text-button" type="button" data-page="${page-1}" ${page===1?'disabled':''}>上一页</button>
            <span>第 ${page} / ${data.pages} 页</span>
            <button class="text-button" type="button" data-page="${page+1}" ${page===data.pages?'disabled':''}>下一页</button>`;
        } catch(error) {
          if(signal.aborted || !search.isConnected || !dialog.open) return;
          result.innerHTML=`<p class="small muted">暂时无法加载第 ${page} 页，请检查连接后重试。</p>
            <button type="button" class="button secondary small" data-retry>重试本页</button>`;
          result.querySelector('[data-retry]').onclick=()=>searchPage(page);
        }
      },delay);
    }
    search.addEventListener('submit',event=>{event.preventDefault();searchPage(1);});
    input.addEventListener('input',event=>{if(!event.isComposing)searchPage(1,220);});
    input.addEventListener('compositionend',()=>searchPage(1,220));
    pages.addEventListener('click',event=>{
      const button=event.target.closest('button[data-page]');
      if(button) searchPage(Number(button.dataset.page));
    });
    result.addEventListener('click',event=>{
      const button=event.target.closest('button[data-index]');
      if(button && !button.disabled) choose(books[button.dataset.index]);
    });
    form.querySelector('[data-back-to-books]').addEventListener('click',()=>{
      if(!form.elements.recommendation.value.trim() || confirm(`重选${workLabel}会清空当前推荐语，确定重选吗？`)) choose(null);
    });
    searchPage(1);
  }
  async function addToListDialog(work) {
    const origin=renderId;
    listLookup?.abort();
    const lookup=new AbortController();
    listLookup=lookup;
    const {signal}=lookup;
    const lists=[];
    let page=1,pages=1;
    try {
      do {
        const path='/api/lists?owner=me&work_id='+work.id+'&page='+page;
        const adding=[...pendingWrites].filter(([,write])=>eq(write.workId,work.id));
        let data=await api(path,{signal});
        // 重新打开时，若已查到加入结果，不必等待上一个弹窗的响应。
        const missing=adding.filter(([,write])=>data.items.some(item=>
          !item.contains_work && write.path==='/api/lists/'+item.id+'/items'));
        if (missing.length && !signal.aborted) {
          await Promise.allSettled(missing.map(([request])=>request));
          data=await api(path,{signal});
        }
        if(signal.aborted || origin!==renderId)return;
        lists.push(...data.items);
        pages=number(data.pages)||1;
        page++;
      } while(page<=pages);
    } catch(error) {
      if(!signal.aborted && origin===renderId) throw error;
      return;
    } finally {
      if(listLookup===lookup) listLookup=null;
    }
    if(!lists.length) return newListDialog(work);
    chooseList(work,lists);
  }
  function chooseList(work,lists,selectedId=null,recommendation='') {
    selectedId ??= lists.find(item=>!item.contains_work && !item.removed)?.id;
    const counts=new Map();
    for (const item of lists) counts.set(item.name,(counts.get(item.name)||0)+1);
    function listLabel(item){
      const chars=Array.from(item.name);
      const name=chars.length>14 ? chars.slice(0,6).join('')+'…'+chars.slice(-4).join('') : item.name;
      if(item.removed)return '已删除 · '+name;
      return (item.contains_work?'已加入 · ':'')+(counts.get(item.name)>1?'#'+item.id+' ':'')+name+' · '+itemCount(number(item.item_count));
    }
    openDialog('加入我的豆列',`<p class="dialog-note">把《${e(work.title)}》加入一个豆列。</p><form data-form="add-list-item"><div class="field"><label for="target-list">选择豆列</label><select id="target-list" name="list_id" aria-describedby="selected-list-name membership-note" required>${lists.map(l=>`<option value="${l.id}" ${eq(l.id,selectedId)?'selected':''}>${e(listLabel(l))}</option>`).join('')}</select><span class="help" id="selected-list-name" aria-live="polite"></span><span class="help" id="membership-note" role="status"></span></div><div class="field"><label for="recommendation">推荐语</label><textarea id="recommendation" name="recommendation" data-limit="500" required rows="3" placeholder="为什么想把这部作品推荐给大家？"></textarea><span class="help writing-help">推荐语必填<span class="counter">${Array.from(recommendation).length} / 500</span></span></div><div class="form-error" role="alert"></div><div class="button-row"><button class="text-button small" type="button" data-action="create-another-list">＋ 新建一个豆列</button></div><div class="dialog-actions"><button class="button secondary" type="button" data-action="close-dialog">取消</button><button class="button" type="submit">加入豆列</button></div></form>`,{type:'add-item',work,lists});
    const note=dialogBody.querySelector('#recommendation');
    note.value=recommendation;
    checkLength(note);
    const select=dialogBody.querySelector('#target-list');
    function updateMembership(){
      const item=lists[select.selectedIndex];
      const exists=item?.contains_work;
      dialogBody.querySelector('#selected-list-name').textContent=
        item && (Array.from(item.name).length>14 || counts.get(item.name)>1 || select.clientWidth<260 && item.name.length>8)
          ? item.name+(item.removed?'':' · '+itemCount(number(item.item_count))) : '';
      dialogBody.querySelector('#membership-note').textContent=item?.removed ?
        '这个豆列已删除。可以另选或新建豆列，推荐语仍然保留。' : exists ?
        (lists.every(item=>item.contains_work)?'这部作品已在你的所有豆列中。可以新建豆列。':'这部作品已在该豆列中，请选择其他豆列。') : '';
      select.form.querySelector('[type="submit"]').disabled=!item || !!(exists || item.removed);
      setFormError(select.form,'');
    }
    select.addEventListener('change',updateMembership);
    updateMembership();
  }
  async function setReadingStatus(button) {
    const {status,workId}=button.dataset;
    const panel=button.closest('.personal-panel');
    const controls=panel.querySelectorAll('[data-action="status"]');
    controls.forEach(el=>{el.disabled=true;});
    panel.setAttribute('aria-busy','true');
    try {
      const result=await api('/api/works/'+workId+'/status',status
        ? {method:'PUT',body:{status}} : {method:'DELETE'});
      if(!panel.isConnected)return;
      currentDetail.status=result.status;
      const labels=statusLabels(currentDetail.work);
      panel.querySelector('#reading-state').textContent='当前：'+(labels[result.status]||'还未标记');
      for(const el of controls){
        if(!el.dataset.status){ el.hidden=!result.status; continue; }
        const selected=el.dataset.status===result.status;
        el.classList.toggle('selected',selected);
        el.setAttribute('aria-pressed',String(selected));
      }
      toast(result.status?'已标记为“'+labels[result.status]+'”。':'已取消状态标记。');
    } finally {
      panel.removeAttribute('aria-busy');
      controls.forEach(el=>{el.disabled=pendingReviews.has(workId);});
    }
  }
  async function deleteFromList(button) {
    const {listId,workId}=button.dataset;
    const path='/api/lists/'+listId;
    try {
      await api(workId ? path+'/items/'+workId : path,{method:'DELETE'});
    } catch(error) {
      if(!button.isConnected) return;
      if(unknownWrite(error)) {
        // 删除结果不明时只读核对，避免再次发送删除请求。
        let latest;
        try {
          latest=await api(path);
        } catch(readError) {
          if(!button.isConnected) return;
          if(readError.status!==404 || readError.code!=='not_found') {
            toast('暂时无法核对豆列，请恢复连接后刷新页面。',true);
            return;
          }
        }
        if(!button.isConnected) return;
        if(latest) {
          renderListDetail(listId,renderId,latest);
          if(!workId) toast('豆列仍在，请确认后再试。',true);
          else if(latest.items.some(item=>eq(item.work.id,workId))) toast('作品仍在豆列中，请确认后再试。',true);
          else toast('已核对，作品已移出豆列。');
          return;
        }
      } else if(error.status!==404 || error.code!=='not_found') throw error;
      toast('豆列已不存在。');
      location.hash=href('lists',{owner:'me'});
      return;
    }
    if(!button.isConnected) return;
    if(workId) {
      toast('已从豆列移除。');
      await loadRoute({preserveScroll:true});
    } else {
      toast('豆列已删除。');
      location.hash=href('lists',{owner:'me'});
    }
  }
  async function mutateButton(button,job) {
    button.disabled=true;
    try {await job();} catch(error) {
      if(!button.isConnected)return;
      const action=button.dataset.action;
      if(unknownWrite(error) && ['status','like','follow'].includes(action)) {
        toast('未收到完整结果，正在重新读取当前页面。');
        await refreshKeepingSearch();
      } else if(error.code==='duplicate' && (action==='like' || action==='follow')) {
        toast(error.message);
        await refreshKeepingSearch();
      } else {
        toast(error.message,true);
      }
    } finally {if(button.isConnected && button.dataset.action!=='status') button.disabled=false;}
  }
  document.addEventListener('click',async event=>{
    if(event.target.closest('.skip-link')){event.preventDefault();main.focus();return;}
    const navLink = event.target.closest('.site-header a[href^="#/"]');
    if (!session.csrf_token && navLink?.hash===location.hash && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
      event.preventDefault();
      return start();
    }
    const button=event.target.closest('[data-action]');
    if(!button) return;
    const action=button.dataset.action;
    if(action==='discard-draft'){
      const form=button.form;
      const saved=currentDetail.own_review;
      if(pendingReviews.has(form.dataset.workId) || !confirm(saved ?
        '撤销本次修改，恢复已保存的评价吗？' : '确定放弃这份未发表的评价吗？')) return;
      form.querySelectorAll('[name="rating"]').forEach(el=>{el.checked=eq(el.value,saved?.rating);});
      form.elements.body.value=saved?.body ?? '';
      form.dataset.version=savedVersion(saved);
      reviewDrafts.delete(form.dataset.workId);
      hasUnsavedInput=false;
      setFormError(form,'');
      checkLength(form.elements.body);
      updateDiscard(form);
      form.elements.body.focus();
      return;
    }
    if(action==='use-saved'||action==='keep-draft'){
      const form=button.closest('form');
      form.dataset.version=savedVersion(currentDetail.own_review);
      if(action==='use-saved'){
        hasUnsavedInput=false;
        reviewDrafts.delete(form.dataset.workId);
        await loadRoute({preserveScroll:true});
      } else {
        form.querySelector('.review-conflict').remove();
        lockReview(false);
        saveReviewDraft();
        form.elements.body.focus();
      }
      return;
    }
    if(action==='focus-review'){event.preventDefault();focusReview();return;}
    if(action==='jump'){
      jumpToSection(document.getElementById(button.dataset.section));
      return;
    }
    if(action==='toggle-summary'){
      const expand=button.getAttribute('aria-expanded')!=='true';
      document.getElementById('summary-preview').hidden=expand;
      document.getElementById('summary-full').hidden=!expand;
      button.setAttribute('aria-expanded',expand?'true':'false');button.textContent=expand?'收起简介':'展开完整简介';
      if(!expand)button.closest('.summary-block').scrollIntoView({block:'start'});
      return;
    }
    if(action==='retry'){loadRoute();return;}
    if(action==='close-dialog'){cancelDialog();return;}
    if(action==='new-list'){if(!signedIn()){location.hash=loginHref();return;}newListDialog();return;}
    if(action==='create-another-list'){
      newListDialog(dialogContext.work,{lists:dialogContext.lists,selectedId:dialogBody.querySelector('#target-list').value,
        recommendation:dialogBody.querySelector('#recommendation').value});
      return;
    }
    if(['like','follow','add-to-list','status'].includes(action)&&!signedIn()){toast('请先登录后再操作。');location.hash=loginHref();return;}
    await mutateButton(button,async()=>{
      if(action==='logout') {
        if((hasUnsavedInput||reviewDrafts.size)&&!confirm('还有未保存的评价，退出登录会丢弃草稿。确定退出吗？')) return;
        const result=await api('/api/auth/logout',{method:'POST',body:{}});
        if(!result) return;
        changeAccount(result);
        accountEvents?.postMessage('changed');
        toast('已退出登录。');
        if(location.hash==='#/works') await loadRoute(); else location.hash='#/works';
      } else if(action==='status') {
        await setReadingStatus(button);
      } else if(action==='like') {
        const liked=button.dataset.liked==='1';
        const result=await api('/api/reviews/'+button.dataset.reviewId+'/like',{method:liked?'DELETE':'POST',...(!liked?{body:{}}:{})});
        button.dataset.liked=result.liked_by_me?'1':'0';button.classList.toggle('liked',!!result.liked_by_me);button.setAttribute('aria-pressed',result.liked_by_me?'true':'false');button.innerHTML=`${result.liked_by_me?'已点赞':'有用'} <span>${number(result.like_count)}</span>`;
      } else if(action==='follow') {
        const following=button.dataset.following==='1';
        await api('/api/users/'+button.dataset.userId+'/follow',{method:following?'DELETE':'POST',...(!following?{body:{}}:{})});
        if(!button.isConnected) return;
        toast(following?'已取消关注。':'已关注，可以在关注动态中查看新评价。');
        await refreshKeepingSearch();
      } else if(action==='add-to-list') {
        await addToListDialog({id:button.dataset.workId,title:button.dataset.workTitle});
      } else if(action==='delete-review') {
        if(!confirm('确定删除你对这部作品的评分与短评吗？删除后可以重新评价。')) return;
        await writeReview(button.dataset.workId);
      } else if(action==='delete-list') {
        if(!confirm(`确定删除豆列“${button.dataset.listName}”吗？其中的作品仍可浏览。`)) return;
        await deleteFromList(button);
      } else if(action==='remove-item') {
        if(!confirm(`确定将《${button.dataset.workTitle}》移出豆列吗？该条目的推荐语也会删除。`))return;
        await deleteFromList(button);
      }
    });
  });
  document.addEventListener('submit',async event=>{
    const form=event.target.closest('form[data-form]');
    if(!form) return;
    event.preventDefault();
    form.querySelectorAll('[data-limit]').forEach(checkLength);
    if(!form.reportValidity())return;
    const kind=form.dataset.form;
    const values=Object.fromEntries(new FormData(form));
    if(kind==='work-search') {
      location.hash=href(form.dataset.ranking==='1'?'ranking':'works',{q:values.q.trim(),tag:values.tag,sort:values.sort,kind:values.kind});return;
    }
    if(kind==='people-search'){location.hash=href('people',{q:values.q.trim()});return;}
    const submit=form.querySelector('[type="submit"]');
    if(submit.disabled)return;
    const previous=submit.textContent;
    const origin=dialog.contains(form)?dialogContext:null;
    const targetListId=kind==='pick-book'?origin?.listId:values.list_id;
    const staleDialog=()=>origin && (!dialog.open || !form.isConnected || origin!==dialogContext);
    let blockResubmit=false, checkedList=null;
    const fields=origin?form.querySelectorAll('input,textarea,select,[data-back-to-books],[data-action="create-another-list"]'):[];
    if(origin) form.setAttribute('aria-busy','true');
    fields.forEach(el=>{el.disabled=true;});
    submit.disabled=true;
    submit.textContent=kind==='login'?'正在登录…':kind==='register'?'正在注册…':'正在保存…';
    setFormError(form,'');
    try {
      if(kind==='login'||kind==='register') {
        const body={username:values.username.trim(),password:values.password,...(kind==='register'?{nickname:values.nickname.trim()}:{})};
        const loginPage=location.hash;
        const result=await api('/api/auth/'+kind,{method:'POST',body});
        if(!result) return;
        changeAccount(result);
        accountEvents?.postMessage('changed');
        toast(kind==='register'?'账号已创建，欢迎加入。':'登录成功。');
        if (!form.isConnected || location.hash!==loginPage) return await refreshKeepingSearch();
        const next=form.dataset.next;
        location.replace(next&&/^#\/(?!login|register)/.test(next)?next:'#/works');
      } else if(kind==='review') {
        const rating=Number(values.rating);
        if(!Number.isInteger(rating)||rating<1||rating>5)throw new Error('请选择 1–5 星评分。');
        await writeReview(form.dataset.workId,{rating,body:values.body});
      } else if(kind==='new-list') {
        if(!values.name.trim())throw new Error('请填写豆列名称。');
        const {work,previous}=dialogContext;
        const result=await api('/api/lists',{method:'POST',body:{name:values.name.trim(),description:values.description.trim()}});
        if(staleDialog())return;
        toast('豆列已创建。');
        if(work) {
          chooseList(work,[result,...(previous?.lists||[])],result.id,previous?.recommendation);
        } else {dialog.close();location.hash=href('lists/'+result.id);}
      } else if(kind==='add-list-item'||kind==='pick-book') {
        if(!values.recommendation.trim())throw new Error('请填写推荐语。');
        const numericId=Number(origin.work.id);
        const workId=Number.isSafeInteger(numericId) ? numericId : String(origin.work.id);
        const recommendation=values.recommendation.trim();
        try {
          await api('/api/lists/'+targetListId+'/items',{method:'POST',body:{work_id:workId,recommendation}});
        } catch(error) {
          if(!unknownWrite(error) || staleDialog()) throw error;
          // 回复可能在保存后中断，只读回豆列，不自动重发推荐语。
          submit.textContent='正在核对…';
          try {
            checkedList=await api('/api/lists/'+targetListId);
          } catch(readError) {
            if(readError.status===404) throw readError;
            throw error;
          }
          const saved=checkedList.items.find(item=>eq(item.work.id,workId));
          if(!saved) throw new Error('暂未查到这部作品。推荐语仍保留，可以再次提交。');
          if(saved.recommendation!==recommendation) {
            const conflict=new Error('这部作品已在豆列中，已保存的推荐语不同。');
            conflict.code='duplicate';
            throw conflict;
          }
        }
        if(staleDialog()){
          if(kind==='pick-book' && !dialog.open && origin.page===renderId) await loadRoute({preserveScroll:true});
          return;
        }
        dialog.close();
        if(kind==='pick-book') {
          const routeOnSave=location.hash;
          if(checkedList) renderListDetail(targetListId,renderId,checkedList);
          else await loadRoute({preserveScroll:true});
          if(location.hash!==routeOnSave) return;
          const entry=main.querySelector('[data-entry="'+origin.work.id+'"]');
          if(!entry) return;
          entry.dataset.added='true';
          entry.insertAdjacentHTML('beforeend','<div class="entry-saved"><span role="status">✓ 已加入豆列</span><button type="button" class="button secondary small">继续添加</button></div>');
          const more=entry.querySelector('.entry-saved button');
          more.addEventListener('click',()=>main.querySelector('#pick-book').click());
          more.focus({preventScroll:true});
          entry.scrollIntoView({block:'nearest',behavior:'instant'});
          if(more.getBoundingClientRect().bottom>innerHeight) more.scrollIntoView({block:'center'});
        } else {
          toast('已加入豆列。');
          const panel=main.querySelector('#my-review');
          if(panel && eq(origin.work.id,currentDetail?.work.id)) {
            panel.querySelector('.entry-saved')?.remove();
            panel.insertAdjacentHTML('beforeend',`<div class="entry-saved"><span>✓ 已加入“${e(origin.lists.find(item=>eq(item.id,targetListId))?.name)}”</span><a href="${href('lists/'+targetListId,{book:origin.work.id})}">查看豆列 →</a></div>`);
          }
        }
      }
    } catch(error) {
      if(staleDialog() || !form.isConnected)return;
      if(kind==='new-list' && unknownWrite(error)) {
        origin.creationUnconfirmed=true;
        blockResubmit=true;
        const message=setFormError(form,'未能确认豆列是否已创建，请先查看“我的豆列”，以免重复创建。');
        const link=document.createElement('a');
        link.href=href('lists',{owner:'me'});
        link.target='_blank';
        link.rel='noopener';
        link.textContent='在新页面查看我的豆列';
        const retry=document.createElement('button');
        retry.type='button';
        retry.className='text-button';
        retry.textContent='已确认未创建，允许重试';
        retry.addEventListener('click',()=>{
          if (staleDialog() || !form.isConnected) return;
          origin.creationUnconfirmed=false;
          submit.disabled=false;
          setFormError(form,'');
          submit.focus();
        });
        message.append(' ',link,' ',retry);
        return;
      }
      const adding=kind==='add-list-item' || kind==='pick-book';
      const duplicate=error.code==='duplicate';
      let latest=checkedList, removed=false;
      if(adding && !latest && (error.status===404 || (duplicate && kind==='add-list-item'))) {
        try {
          latest=await api('/api/lists/'+targetListId);
        } catch(readError) {
          removed=readError.status===404;
        }
        if(staleDialog())return;
      }
      if(kind==='add-list-item' && (duplicate || removed)) {
        const list=origin.lists.find(item=>eq(item.id,targetListId));
        list.removed=removed;
        list.contains_work=!removed && (!latest || latest.items.some(item=>eq(item.work.id,origin.work.id)));
        if(latest) list.item_count=latest.list.item_count;
        chooseList(origin.work,origin.lists,targetListId,values.recommendation);
      } else if(kind==='pick-book' && removed) {
        origin.listRemoved=true;
        blockResubmit=true;
        const back=document.createElement('button');
        back.type='button';
        back.className='button secondary';
        back.dataset.action='close-dialog';
        back.textContent='返回我的豆列';
        form.querySelector('[data-back-to-books]').replaceWith(back);
        setFormError(form,'豆列已删除。推荐语仍保留，可以先复制再返回。');
      } else if(unknownWrite(error) && kind==='pick-book') {
        origin.refreshList=true;
        setFormError(form,'未收到完整结果。请先查看豆列，确认作品是否已加入。');
      } else if(duplicate && kind==='pick-book') {
        origin.included.add(origin.work.id);
        origin.refreshList=true;
        blockResubmit=true;
        setFormError(form,'这部作品已在该豆列中。推荐语仍保留，可以复制后重选。');
      } else {
        setFormError(form,error.message);
      }
    } finally {
      if(origin) form.removeAttribute('aria-busy');
      fields.forEach(el=>{el.disabled=false;});
      if(submit.isConnected){submit.disabled=blockResubmit;submit.textContent=previous;}
    }
  });
  // PostgreSQL varchar and Python count Unicode code points. Native maxlength counts UTF-16 units.
  function checkLength(input) {
    const limit=Number(input.dataset.limit);
    if(!limit) return;
    const minimum=Number(input.dataset.min || 0);
    const value=input.type==='password' ? input.value : input.value.trim();
    const length=Array.from(value).length;
    let error='';
    if(length>limit) error='超出 '+(length-limit)+' 个字符，请缩短后再提交。';
    else if(length && length<minimum) error='请至少输入 '+minimum+' 个字符。';
    else if(input.required && input.value && !input.value.trim()) error='不能只输入空格。';
    input.setCustomValidity(error);
    if(error) input.setAttribute('aria-invalid','true');
    else input.removeAttribute('aria-invalid');
    const counter=input.closest('.field')?.querySelector('.counter');
    if(counter) {
      counter.textContent=error || length+' / '+limit;
      counter.classList.toggle('over-limit',!!error);
    }
  }
  document.addEventListener('input',event=>{
    if(event.target.matches('[data-limit]')) checkLength(event.target);
  },true);
  function updateDraft(event) {
    const form=event.target.closest('form[data-form="review"]');
    // 移除旧表单时，仍有焦点的输入框可能再触发一次 change。
    if(form && eq(form.dataset.owner,session.user?.id) && eq(form.dataset.workId,currentDetail?.work.id)){
      hasUnsavedInput=!eq(form.querySelector('[name="rating"]:checked')?.value||'',currentDetail?.own_review?.rating||'') ||
        form.elements.body.value!==(currentDetail?.own_review?.body||'');
      if(hasUnsavedInput) saveReviewDraft();
      else {
        reviewDrafts.delete(form.dataset.workId);
        if(form.querySelector('.review-conflict')){
          form.querySelector('.review-conflict').remove();
          form.dataset.version=savedVersion(currentDetail.own_review);
          lockReview(false);
        }
      }
      updateDiscard(form);
    }
  }
  document.addEventListener('input',updateDraft);
  document.addEventListener('change',updateDraft);
  function dialogWarning(leaving=false) {
    if (!dialog.open || !dialogContext) return '';
    const form=dialogBody.querySelector('form[data-form]');
    if (!form || form.hidden) return '';
    if (form.getAttribute('aria-busy')==='true') return '请求已经发出，关闭后仍可能保存。确定关闭吗？';
    if (dialogContext.type==='new-list') {
      if (dialogContext.creationUnconfirmed) return '未能确认创建结果，关闭后请先查看“我的豆列”。确定关闭吗？';
      if (form.elements.name.value.trim() || form.elements.description.value.trim()) {
        return '豆列还没有创建，关闭会丢失已填内容。确定关闭吗？';
      }
      if (leaving && dialogContext.previous?.recommendation?.trim()) return '离开后将丢失推荐语，确定离开吗？';
    }
    if (form.elements.recommendation?.value.trim()) return '推荐语还没有保存，关闭会丢失当前内容。确定关闭吗？';
    return '';
  }
  function cancelDialog() {
    const previous=dialogContext?.previous;
    const listRemoved=dialogContext?.listRemoved;
    const warning=dialogWarning();
    if(warning && !confirm(warning)) return;
    if(previous) chooseList(dialogContext.work,previous.lists,previous.selectedId,previous.recommendation);
    else {
      dialog.close();
      if(listRemoved) location.hash=href('lists',{owner:'me'});
      else if(dialogContext?.refreshList && dialogContext.page===renderId) loadRoute({preserveScroll:true});
    }
  }
  // 忽略长按产生的重复事件，避免重复确认。
  dialog.addEventListener('keydown',event=>{
    if(event.key!=='Escape' || event.defaultPrevented || event.isComposing) return;
    event.preventDefault();
    if(!event.repeat) cancelDialog();
  });
  dialog.addEventListener('cancel',event=>{event.preventDefault();cancelDialog();});
  dialog.addEventListener('click',event=>{if(event.target===dialog){const r=dialog.getBoundingClientRect();if(event.clientX<r.left||event.clientX>r.right||event.clientY<r.top||event.clientY>r.bottom)cancelDialog();}});
  dialog.addEventListener('close',()=>{if(!dialog.open)dialogContext=null;});
  function leaveWarning(hash) {
    const sameWork=activeHash.split('?')[0]===hash.split('?')[0];
    return dialogWarning(true) || (hasUnsavedInput && !sameWork && '评价还没有保存，确定离开当前页面吗？');
  }
  let approvedHash='';
  function confirmRoute(event,hash) {
    const warning=leaveWarning(hash);
    if(!warning) return;
    if(confirm(warning)) approvedHash=hash;
    else event.preventDefault();
  }
  if(window.navigation){
    window.navigation.addEventListener('navigate',event=>{
      if(!event.hashChange || !event.cancelable || event.defaultPrevented || restoringHash) return;
      confirmRoute(event,new URL(event.destination.url).hash);
    });
  } else {
    window.addEventListener('click',event=>{
      if(event.defaultPrevented || event.button!==0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      const link=event.target.closest('a[href^="#/"]');
      if(link && !link.target && link.hash!==location.hash) confirmRoute(event,link.hash);
    });
  }
  window.addEventListener('hashchange',()=>{
    if (!session.csrf_token) {
      start();
      return;
    }
    if(restoringHash){restoringHash=false;return;}
    const warning=approvedHash===location.hash ? '' : leaveWarning(location.hash);
    approvedHash='';
    if(warning && !confirm(warning)) {
      restoringHash=true;location.hash=activeHash;return;
    }
    const restore = bookOrigin && location.hash===bookOrigin.hash &&
      activeHash.split('?')[0]==='#/works/'+bookOrigin.id ? bookOrigin : null;
    rememberListOrigin(activeHash, location.hash);
    rememberBookOrigin(activeHash, location.hash);
    activeHash=location.hash;
    if(dialog.open)dialog.close();
    loadRoute({restore,moveFocus:true});
  });
  window.addEventListener('beforeunload',event=>{if(hasUnsavedInput || reviewDrafts.size || dialogWarning(true)){event.preventDefault();event.returnValue='';}});
  const backTop=document.getElementById('back-top');
  const compactHeader=matchMedia('(max-width:700px)');
  function placeBackTop(){
    if(compactHeader.matches) document.querySelector('.brand').after(backTop);
    else document.querySelector('.site-footer').after(backTop);
  }
  compactHeader.addEventListener('change',placeBackTop);
  placeBackTop();
  window.addEventListener('scroll',()=>{backTop.hidden=window.scrollY<450;},{passive:true});
  backTop.addEventListener('click',()=>window.scrollTo({top:0,behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth'}));
  async function start() {
    // 等待会话期间多次切页只发一次请求，成功后读取最新的地址。
    if (initialSession || session.csrf_token) return;
    const request = new AbortController();
    initialSession = request;
    const retry=document.getElementById('start-retry');
    if(retry) {
      retry.disabled=true;
      retry.textContent='正在重新连接…';
      main.setAttribute('aria-busy','true');
    }
    try {
      const next=await api('/api/session',{signal:request.signal});
      if (request.signal.aborted) return;
      if (!next?.csrf_token) throw new Error('未能取得登录状态，请重新连接。');
      session=next;
    } catch(error) {
      if (request.signal.aborted) return;
      showSessionError(error.message);
      return;
    } finally {
      if (initialSession===request) initialSession=null;
    }
    activeHash=location.hash||'#/works';
    rememberBookOrigin('',activeHash);
    await loadRoute();
  }
  start();
})();
