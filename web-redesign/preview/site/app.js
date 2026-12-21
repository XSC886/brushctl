/* BrushCtl 控制台（零依赖，纯 DOM）
   经典脚本、全局函数：HTML 里的 onclick 和 dashboard.test.cjs 都按函数名调用。 */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
// 单引号也转义：属性一律用双引号写，但只要有一处拼进单引号上下文就会漏。
const esc = (s) => String(s ?? '').replace(/[<>&"']/g,
  (c) => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;', "'": '&#39;' }[c]));
// 内嵌 SVG 图标（符号表在 index.html 顶部）
const setCls = (el, cls, on) => { if (el) el.classList[on ? 'add' : 'remove'](cls); };
const ic = (n, cls = '') => `<svg class="ic${cls ? ' ' + cls : ''}" aria-hidden="true"><use href="#i-${n}"/></svg>`;

/* 服务端可以要求 X-Brush-Token（config.yaml 里的 server.token）。
   用法：第一次带 ?token=xxx 打开页面，之后记在 localStorage 里，
   以后直接访问 /ui/ 也能用。token 为空时这一段完全无副作用。 */
const TOKEN_KEY = 'brushctl_token';
let TOKEN = new URLSearchParams(location.search).get('token')
  || localStorage.getItem(TOKEN_KEY) || '';
if (TOKEN) {
  localStorage.setItem(TOKEN_KEY, TOKEN);
  // 地址栏里不要长期挂着 token（会被记进历史/截图）
  if (location.search.includes('token=')) {
    history.replaceState(null, '', location.pathname);
  }
}

let authPromptAfter = 0;

function formatError(error) {
  const detail = error?.detail;
  const text = Array.isArray(detail) ? detail.map((x) => typeof x === 'object' ? (x.msg || JSON.stringify(x)) : x).join('; ')
    : detail && typeof detail === 'object' ? JSON.stringify(detail) : error?.message || String(error);
  return String(text).slice(0, 240);
}

// timeoutMs：普通接口 8 秒够用；扫课程 / 刷任务点要开浏览器、跑几分钟，
// 必须由调用方放大，否则前端自己先 abort —— 面板上就显示「超时」。
async function api(path, { body, method = body === undefined ? 'GET' : 'POST', signal, timeoutMs = 8000 } = {}) {
  const timeout = new AbortController();
  const timer = setTimeout(() => timeout.abort(new DOMException('Request timed out', 'TimeoutError')), timeoutMs);
  const requestSignal = timeout.signal;
  if (signal) {
    if (signal.aborted) timeout.abort(signal.reason);
    else signal.addEventListener('abort', () => timeout.abort(signal.reason), { once: true });
  }
  const sentToken = TOKEN;
  const headers = {};
  if (sentToken) headers['X-Brush-Token'] = sentToken;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  let r;
  try {
    r = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body), signal: requestSignal });
  } catch (e) {
    if (requestSignal.aborted && !signal?.aborted) {
      throw new Error('请求超时：后端还在跑（扫课程/刷任务点本来就慢），过一会儿刷新页面看结果');
    }
    throw e;
  } finally { clearTimeout(timer); }
  const txt = await r.text();
  let data = null;
  try { data = txt ? JSON.parse(txt) : null; } catch { data = txt; }
  if (r.status === 401 && !signal?.aborted && sentToken === TOKEN && Date.now() >= authPromptAfter) {
    const t = prompt('这个服务要访问令牌（config.yaml 的 server.token）：', TOKEN);
    authPromptAfter = Date.now() + 5000;
    if (t?.trim()) { TOKEN = t.trim(); localStorage.setItem(TOKEN_KEY, TOKEN); }
  }
  if (!r.ok) {
    const detail = (data && (data.detail || data.message)) || (r.status === 401 ? '需要访问令牌' : txt);
    const detailText = Array.isArray(detail) ? detail.map((x) => typeof x === 'object' ? (x.msg || JSON.stringify(x)) : x).join('; ') : typeof detail === 'object' ? JSON.stringify(detail) : String(detail);
    const error = new Error(`HTTP ${r.status}${detail ? ' · ' + detailText.slice(0, 160) : ''}`);
    error.status = r.status;
    throw error;
  }
  return data;
}

/* 提示条。isErr 红色；busyKind 为真时显示转圈，表示「正在进行」，停留更久直到被下一条替换。 */
function toast(msg, isErr, busyKind) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast show' + (isErr ? ' err' : busyKind ? ' busy' : '');
  clearTimeout(t._h);
  const ms = busyKind ? 45000 : Math.min(8000, Math.max(2600, String(msg).length * 130));
  t._h = setTimeout(() => (t.className = 'toast'), ms);
}
const toastBusy = (msg) => toast(msg, false, true);

const pad2 = (n) => String(n).padStart(2, '0');
const fmtTime = (s) => (s ? new Date(s * 1000).toLocaleString('zh-CN', { hour12: false }) : '-');
/* 列表里用的短时间：今天只显示 时:分，今年显示 月-日 时:分 */
function fmtShort(s) {
  if (!s) return '-';
  const d = new Date(s * 1000), n = new Date();
  const hm = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  if (d.toDateString() === n.toDateString()) return hm;
  const md = `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
  return d.getFullYear() === n.getFullYear() ? `${md} ${hm}` : `${d.getFullYear()}-${md} ${hm}`;
}
const STATE_ZH = {
  active: '可用', cooling: '冷却中', dead: '失效',
  queued: '排队中', running: '运行中', done: '已完成', blocked: '已阻塞',
  failed: '失败', cancelled: '已取消', waiting: '等待中',
  captured: '已抓取', error: '出错', closed: '已关闭',
};
const pill = (v) => `<span class="pill ${esc(v)}">${esc(STATE_ZH[v] || v)}</span>`;

/* ---------------------------------------------------------------- 渲染保护
   自动刷新每几秒重画一次列表。重画会替换 DOM，手指刚按下的按钮、正在输入的框
   会被抢走。这里统一收口：内容没变不动；用户正按着或正在输入就先攒着，松手后再画。 */
let pointerHeld = false, pointerTarget = null, flushTimer = null;
const pendingRender = new Map();

function interactingWith(el) {
  if (!el?.contains) return false;
  if (pointerHeld && pointerTarget && el.contains(pointerTarget)) return true;
  const a = document.activeElement;
  return !!(a && a !== document.body && el.contains(a) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName));
}

function paintNow(el, html) {
  const sc = document.scrollingElement;
  const y = sc ? sc.scrollTop : null;
  el.innerHTML = html;
  el._html = html;
  pendingRender.delete(el);
  applyBusy();
  if (y !== null && sc.scrollTop !== y) sc.scrollTop = y;     // 重画不能让页面跳位
}

function setHTML(el, html) {
  if (!el) return false;
  if (el._html === html) { pendingRender.delete(el); return false; }
  if (interactingWith(el)) { pendingRender.set(el, html); return false; }
  paintNow(el, html);
  return true;
}

function flushPending() {
  for (const [el, html] of [...pendingRender]) if (!interactingWith(el)) paintNow(el, html);
}

document.addEventListener('pointerdown', (e) => { pointerHeld = true; pointerTarget = e.target; }, true);
['pointerup', 'pointercancel'].forEach((ev) => document.addEventListener(ev, () => {
  pointerHeld = false;
  clearTimeout(flushTimer);
  flushTimer = setTimeout(flushPending, 450);       // 等 click 先处理完再换 DOM
}, true));
document.addEventListener('focusout', () => {
  clearTimeout(flushTimer);
  flushTimer = setTimeout(flushPending, 200);
}, true);

/* ---------------------------------------------------------------- 进行中的操作
   按钮带 data-busy="键"。键在 busy 集合里就保持禁用 + 转圈，
   不管列表被刷新重画多少次，操作没结束就不会变回可点。 */
const busy = new Set();
function applyBusy() {
  for (const b of $$('[data-busy]')) {
    const on = busy.has(b.dataset.busy);
    b.classList.toggle('is-busy', on);
    if (on) { if (!b.disabled) { b.disabled = true; b.dataset.bz = '1'; } }
    else if (b.dataset.bz) { b.disabled = false; delete b.dataset.bz; }
  }
}
function setBusy(key, on) {
  if (on) busy.add(key); else busy.delete(key);
  applyBusy();
}

/* 重绘列表时按 key 恢复折叠状态。 */
const openState = new Map();
let coursesSig = '', tasksSig = '';
function rememberOpen(sel) {
  $$(`${sel} details[data-key]`).forEach((d) => openState.set(d.dataset.key, d.open));
}
const openAttr = (key, dflt) => ((openState.has(key) ? openState.get(key) : dflt) ? 'open' : '');

/* ---------------------------------------------------------------- 标签页 */
const TAB_TITLES = { overview: '概览', courses: '课程', tasks: '任务', logs: '运行日志', learners: '学习者', pool: '号池', settings: '系统设置' };
const MORE_TABS = ['learners', 'pool', 'settings'];
let currentTab = 'overview';
$$('.tab').forEach((b) => b.addEventListener('click', () => {
  selectTab(b.dataset.tab);
}));

function toggleMore(force) {
  const menu = $('#more-menu');
  if (!menu) return;
  const open = force === undefined ? menu.hidden : !!force;
  menu.hidden = !open;
  $('#tab-more')?.setAttribute('aria-expanded', open ? 'true' : 'false');
}

let logTaskId = null;
function selectTab(tab, taskId = null) {
  toggleMore(false);
  if (currentTab !== tab || logTaskId !== taskId) ++modalRequest;
  else if (tab === 'settings' && !lastRefreshError) return;
  if (tab === 'logs' && (currentTab !== 'logs' || logTaskId !== taskId)) {
    $('#logbox').textContent = '正在加载事件…';
    // 每次进日志页都从最上面读起，别沿用上次滚到的位置
    resetLogScroll();
  }
  if (currentTab !== tab && document.scrollingElement) document.scrollingElement.scrollTop = 0;
  currentTab = tab;
  logTaskId = taskId;
  $$('.tab').forEach((x) => x.classList.toggle('active', x.dataset.tab === tab));
  $$('.panel').forEach((p) => p.classList.toggle('active', p.id === `tab-${tab}`));
  setCls($('#tab-more'), 'active', MORE_TABS.includes(tab));
  const title = $('#page-title');
  if (title) title.textContent = TAB_TITLES[tab] || tab;
  updateLogScope();
  return refresh();
}

/* ---------------------------------------------------------------- 数据 */
const cache = { stats: null, pool: null, learners: [], tasks: [], courses: [], slots: null, progress: [], profiles: null };
const LEARNERS_PATH = '/api/learners';
const COURSES_PATH = '/api/courses?include_closed=1&include_hidden=1';
const EVENTS_PATH = '/api/events?limit=120';
let refreshController = null, pollTimer = null, lastRefreshError = '';
let refreshGeneration = 0;

function renderStats(stats) {
  cache.stats = stats;
  renderChips();
  if (currentTab === 'overview') {
    renderAlert();
    if (cache.slots) renderCards();
  }
}

function renderData(key, render) {
  return (data) => { cache[key] = data; render(); };
}

function tabRequests(tab) {
  const stats = ['/api/stats', renderStats];
  switch (tab) {
    case 'overview':
      return [stats,
        ['/api/slots', renderData('slots', () => { renderCards(); renderSlots(); })],
        ['/api/progress', renderData('progress', renderLearnerProgress)],
        ['/api/profiles', renderData('profiles', renderProfiles)]];
    case 'pool':
      return [stats, ['/api/pool', renderData('pool', renderPool)]];
    case 'learners':
    case 'courses':
      return [stats, [LEARNERS_PATH, renderData('learners', renderLearners)],
        [COURSES_PATH, renderData('courses', renderCourses)]];
    case 'tasks':
      return [stats, ['/api/tasks?limit=60', renderData('tasks', renderTasks)]];
    case 'logs':
      return [stats, logTaskId === null ? [EVENTS_PATH, renderLog]
        : [`/api/tasks/${logTaskId}/events?limit=120`, renderTaskEvents]];
    case 'settings':
      return [['/api/config', renderSettings]];
  }
}

function schedulePoll() {
  clearTimeout(pollTimer);
  if (currentTab !== 'settings' && !document.hidden) pollTimer = setTimeout(() => refresh({ poll: true }), nextPollMs());
}

/* 号池额度用完时的全局提醒：视频照刷，章节测验自动跳过 */
function renderAlert() {
  const el = $('#alert');
  const p = (cache.stats || {}).pool || {};
  if (!p.exhausted) { el.hidden = true; el.innerHTML = ''; return; }
  const when = p.resume_at ? new Date(p.resume_at * 1000)
    .toLocaleString('zh-CN', { hour12: false }) : '';
  el.hidden = false;
  el.innerHTML = `<b>搜题酱额度已用完</b> —— 视频和任务点继续刷，` +
    `<b>章节测验自动跳过</b>；${when ? `预计 ${esc(when)} 恢复` : '去「号池」加号'}后可重跑补测验。`;
}

/* 宽表格在手机上变成卡片：从 <thead> 抄列名到每个 <td> 的 data-label。只处理 class="rt" 的表。 */
function labelTables() {
  document.querySelectorAll('table.rt').forEach((t) => {
    const heads = [...t.querySelectorAll('thead th')].map((th) => th.textContent.trim());
    if (!heads.length) return;
    t.querySelectorAll('tbody tr').forEach((tr) => {
      [...tr.children].forEach((cell, i) => {
        if (cell.tagName !== 'TD') return;
        const lab = heads[i] || '';
        if (lab) cell.setAttribute('data-label', lab);
        else cell.removeAttribute('data-label');
        cell.classList.toggle('cell-actions', !!cell.querySelector('button'));
      });
    });
  });
}

async function refresh({ poll = false } = {}) {
  clearTimeout(pollTimer);
  refreshController?.abort();
  const controller = new AbortController();
  const generation = ++refreshGeneration;
  refreshController = controller;
  const tab = currentTab;
  const { signal } = controller;
  try {
    const results = await Promise.allSettled(tabRequests(tab).map(async ([path, render]) => {
      const data = await api(path, { signal });
      if (!signal.aborted && generation === refreshGeneration) render(data);
    }));
    if (signal.aborted || generation !== refreshGeneration) return;
    const errors = results.filter((r) => r.status === 'rejected').map((r) => formatError(r.reason));
    const message = errors.length ? `刷新失败：${errors[0]}` : '';
    const notice = message && (!poll || message !== lastRefreshError);
    lastRefreshError = message;
    const live = $('#live');
    live.className = message ? 'dot stale' : 'dot';
    live.title = message || (tab === 'settings' ? '设置已加载' : `自动刷新中 · 更新于 ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`);
    const net = $('#netbar');
    if (net) { net.hidden = !message; net.textContent = message ? `${message}（会自动重试）` : ''; }
    setCls($('#log-live'), 'stale', !!message);
    if (notice) toast(message, true);
    if (!message && document.hidden) schedulePoll();
  } finally {
    labelTables();
    if (refreshController === controller) refreshController = null;
    if (generation === refreshGeneration) schedulePoll();
  }
}

function renderChips() {
  const s = cache.stats; if (!s) return;
  const t = s.tasks || {};
  setHTML($('#chips'), [
    ['运行', t.running || 0], ['排队', t.queued || 0], ['完成', t.done || 0],
    ['号池', s.pool?.by_status?.active || 0],
    ['题库', (s.bank || {}).count || 0],
  ].map(([k, v]) => `<span class="chip">${k}<b>${v}</b></span>`).join(''));
  const bh = $('#bank-hint');
  if (bh && s.bank) {
    const spent = (s.pool && s.pool.quota_spent_today) || 0;
    bh.textContent = `题库 ${s.bank.count || 0} 题` + (spent ? ` · ${spent} 个号今日额度已用尽` : '');
  }
  if (typeof renderBankOverview === 'function' && currentTab === 'overview') renderBankOverview();
}

function renderCards() {
  const s = cache.stats; if (!s) return;
  const p = s.pool || {};
  const by = p.by_status || {};
  const sl = cache.slots || {};
  const used = p.used_today || 0;
  const card = (k, v, small, cls = '') =>
    `<div class="kpi ${cls}"><div class="k">${k}</div>` +
    `<div class="v">${v}${small ? `<small>${small}</small>` : ''}</div></div>`;
  setHTML($('#cards'), [
    card('今日已用额度', used, '次', used ? '' : 'is-ok'),
    card('租借中', p.inflight || 0, '个号'),
    card('冷却 / 失效', `${by.cooling || 0} / ${by.dead || 0}`, '', by.dead ? 'is-err' : ''),
    card('槽位', sl.n || 0, sl.headless ? '无窗口' : '可见'),
    card('学习者', s.learners || 0, '人'),
    card('执行中', s.tasks?.running || 0, '项'),
  ].join(''));
  const cards = $('#cards');
  if (cards) cards.title = (s.presets || []).join(' · ');
}

function renderSlots() {
  const s = cache.slots || {};
  const active = s.recently_active || [];
  const n = s.n || 0;
  const chips = Array.from({ length: n }, (_, i) => {
    const busyNow = active.includes(i);
    return `<span class="slot ${busyNow ? 'busy' : ''}"><span class="sd"></span>` +
      `<b>#${i}</b>${busyNow ? '运行中' : '空闲'}</span>`;
  }).join('');
  setHTML($('#slots'), (chips ? `<div class="slotrow">${chips}</div>`
    : '<span class="muted">没有槽位</span>')
    + `<div class="slotnote">${n} 个槽位 · ${s.headless ? '无窗口（后台跑）' : '可见窗口'} · 活跃 ${active.length || 0}</div>`);
}

/* ---------------------------------------------------------------- 浏览器档案 */
const fmtBytes = (n) => {
  const v = Number(n) || 0;
  if (v < 1024) return `${v} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let x = v / 1024, i = 0;
  while (x >= 1024 && i < units.length - 1) { x /= 1024; ++i; }
  return `${x < 10 ? x.toFixed(1) : Math.round(x)} ${units[i]}`;
};

let profilesOpen = false, profilesSig = '';

/* 档案表默认折叠：概览页一眼看到体积就够了，明细点「展开」再看。 */
function toggleProfiles(open) {
  profilesOpen = open === undefined ? !profilesOpen : !!open;
  const body = $('#profiles-body');
  const btn = $('#profiles-toggle');
  if (body) body.hidden = !profilesOpen;
  if (btn) {
    btn.textContent = profilesOpen ? '折叠' : '展开';
    btn.setAttribute('aria-expanded', profilesOpen ? 'true' : 'false');
  }
  if (profilesOpen) profilesSig = '';        // 展开时强制重画一遍
  return renderProfiles();
}

/* 档案名自带来源：slotN 是任务槽位，browse-N 是可视化浏览，probe-* 是探测残留 */
function profileKind(it) {
  if (it.kind === 'login') return '登录窗口';
  const n = it.name || '';
  if (n.startsWith('slot')) return '任务槽位';
  if (n.startsWith('browse-')) return '浏览窗口';
  if (n.startsWith('probe-')) return '探测残留';
  return '档案';
}

/* 占用中 > 刚用过（最近 2 分钟有事件）> 空闲 */
function profileState(it) {
  if (it.in_use) return { cls: 'inuse', txt: '使用中' };
  const m = /^slot(\d+)$/.exec(it.name || '');
  const active = ((cache.slots || {}).recently_active) || [];
  if (m && active.includes(Number(m[1]))) return { cls: 'warm', txt: '刚用过' };
  return { cls: 'muted', txt: '空闲' };
}

function renderProfiles() {
  const d = cache.profiles || {};
  const items = d.items || [];
  const hint = $('#profiles-hint');
  if (hint) {
    hint.textContent = items.length
      ? `共 ${items.length} 个 · ${fmtBytes(d.total_bytes)}，其中缓存 ${fmtBytes(d.cache_bytes)}`
      : '';
  }
  if (!profilesOpen) return;                 // 折起来就不用碰 DOM
  const table = $('#profiles-table');
  if (!table) return;
  if (!items.length) {
    setHTML(table, '<tbody><tr><td class="muted">还没有浏览器档案。跑一次任务或登录一次就会生成。</td></tr></tbody>');
    return;
  }
  const sig = items.map((it) => `${it.name}.${it.bytes}.${it.cache_bytes}.${it.in_use}.${profileState(it).txt}`).join('|');
  if (sig === profilesSig) return;
  profilesSig = sig;
  const head = '<thead><tr><th>档案</th><th>类型</th><th>占用</th><th>缓存</th><th>文件</th>'
    + '<th>最后写入</th><th>状态</th><th>操作</th></tr></thead>';
  const body = items.map((it) => {
    const name = esc(it.name);
    const st = profileState(it);
    const cachePct = it.bytes ? Math.round((it.cache_bytes / it.bytes) * 100) : 0;
    return `<tr>
      <td title="${esc(it.path || it.name)}">${name}</td>
      <td class="muted">${esc(profileKind(it))}</td>
      <td class="num">${fmtBytes(it.bytes)}</td>
      <td class="num muted" title="占整体的 ${cachePct}%">${fmtBytes(it.cache_bytes)}</td>
      <td class="num muted">${it.files || 0}</td>
      <td class="muted">${it.mtime ? fmtShort(it.mtime) : '-'}</td>
      <td class="${st.cls}">${st.txt}</td>
      <td>
        <button class="tiny" data-name="${name}" data-mode="cache" data-busy="prof:${name}:cache" onclick="cleanOneProfile(this)" ${it.in_use ? 'disabled' : ''}>清缓存</button>
        <button class="tiny danger" data-name="${name}" data-mode="all" data-busy="prof:${name}:all" onclick="cleanOneProfile(this)" ${it.in_use ? 'disabled' : ''}>删档案</button>
      </td></tr>`;
  }).join('');
  setHTML(table, head + `<tbody>${body}</tbody>`);
  labelTables();
}

function recountProfiles() {
  return runAction('重新统计', async () => {
    toastBusy('正在重新统计档案体积…');
    const d = await api('/api/profiles?refresh=true');
    cache.profiles = d;
    renderProfiles();
    toast('已重新统计');
  }, null, 'recount');
}

async function cleanProfilesFor(names, mode, key) {
  const label = mode === 'all' ? '删除档案（连登录态一起）' : '清缓存';
  if (mode === 'all' && !confirm(`删除 ${names.length} 个档案？里面的登录态会一起丢掉，需要重新登录。`)) return;
  const keys = [key, ...names.map((n) => `prof:${n}:${mode}`)].filter(Boolean);
  keys.forEach((k) => busy.add(k)); applyBusy();
  toastBusy(`${label}中…共 ${names.length} 个档案，可能要几十秒`);
  try {
    const r = await api('/api/profiles/clean', { method: 'POST', body: { names, mode } });
    const failed = Array.isArray(r.failed) ? r.failed : [];
    toast(`${label}完成：释放 ${fmtBytes(r.freed)}，成功 ${(r.ok || []).length} 个`
      + (failed.length ? `，${failed.length} 个没成功` : ''), failed.length > 0);
    if (failed.length) console.warn('档案清理失败', failed);
  } catch (e) {
    toast(`${label}失败：${e.message}`, true);
  }
  await refreshAfterAction();
  keys.forEach((k) => busy.delete(k)); applyBusy();
}

function cleanOneProfile(btn) {
  const name = btn.dataset.name;
  const mode = btn.dataset.mode;
  if (mode === 'all') return cleanProfilesFor([name], 'all');
  return cleanProfilesFor([name], 'cache');
}

/* 批量清理：挑出空闲档案发一次请求。mode === 'all' 才会连登录态一起删。 */
function cleanProfiles(mode) {
  const items = (cache.profiles || {}).items || [];
  const free = items.filter((it) => !it.in_use && (mode === 'all' || it.cache_bytes > 0));
  const names = free.map((it) => it.name);
  if (!names.length) { toast(mode === 'all' ? '没有可删的档案' : '没有可清的缓存'); return; }
  return cleanProfilesFor(names, mode);
}

/* 一键清缓存：所有空闲档案的纯缓存目录一次清掉，登录态不动。 */
function cleanAllCache() {
  const items = (cache.profiles || {}).items || [];
  const free = items.filter((it) => !it.in_use && it.cache_bytes > 0);
  const busyN = items.filter((it) => it.in_use).length;
  if (!free.length) { toast('没有可清的缓存'); return; }
  const total = free.reduce((n, it) => n + (it.cache_bytes || 0), 0);
  if (!confirm(`清掉 ${free.length} 个空闲档案的缓存？预计释放 ${fmtBytes(total)}。`
    + (busyN ? `${busyN} 个正在使用的会跳过。` : '') + '登录状态不受影响。')) return;
  return cleanProfilesFor(free.map((it) => it.name), 'cache', 'cleanall');
}

/* ---------------------------------------------------------------- 题库 */
const BANK_PAGE = 30;
const bankState = { q: '', order: 'new', offset: 0, total: 0 };

function renderBankOverview() {
  const el = $('#bank-overview');
  const hint = $('#bank-overview-hint');
  const b = (cache.stats || {}).bank || {};
  if (hint) hint.textContent = b.count ? `${b.count} 题${b.bare ? ` · 裸答案 ${b.bare}` : ''}` : '';
  if (!el) return;
  setHTML(el, b.count
    ? `共 <b>${b.count}</b> 题${b.bare ? `，其中 <b>${b.bare}</b> 条是裸字母答案（只有 A/B/C，用不上）` : ''}。`
      + '点「查看题库」可以按题干搜、删掉错的。'
    : '题库还是空的。刷课时答对的题会自动存进来。');
}

function openBank() {
  showModal('#modal-bank');
  bankState.offset = 0;
  return loadBank();
}

function bankSearch() {
  const q = $('#bank-q');
  const order = $('#bank-order');
  bankState.q = q ? q.value.trim() : '';
  bankState.order = order ? order.value : 'new';
  bankState.offset = 0;
  return loadBank();
}

/* ---------------------------------------------------------------- 题库导出/导入 */

/* 导出：直接让浏览器下载。带 token（`api()` 会自动加头，但下载走 <a>
   带不了头，所以这里拼 ?token= 查询串）。 */
function bankExport(fmt) {
  const q = new URLSearchParams({ fmt });
  if (TOKEN) q.set('token', TOKEN);
  const a = document.createElement('a');
  a.href = `/api/bank/export?${q.toString()}`;
  a.download = '';
  document.body.appendChild(a);
  a.click();
  a.remove();
  toast(`已导出 ${String(fmt).toUpperCase()}`);
}

/* 导入：读文件内容 POST 过去。默认只补新题（overwrite 不勾），
   被拒的条目不静默丢，列在提示里。 */
async function bankImportFile(input) {
  const file = input.files && input.files[0];
  if (!file) return;
  const overwrite = !!($('#bank-overwrite') && $('#bank-overwrite').checked);
  let text;
  try {
    text = await file.text();
  } catch (e) {
    toast(`读文件失败：${e.message}`, true);
    input.value = '';
    return;
  }
  toastBusy(`正在导入 ${file.name}…`);
  try {
    const r = await api('/api/bank/import', {
      method: 'POST',
      body: { text, filename: file.name, overwrite },
    });
    const bits = [`新增 ${r.added}`];
    if (r.updated) bits.push(`覆盖 ${r.updated}`);
    if (r.skipped) bits.push(`已存在 ${r.skipped}`);
    if (r.bad_count) bits.push(`被拒 ${r.bad_count}`);
    toast(`${bits.join(' · ')} — 题库共 ${r.count} 题`, r.bad_count > 0);
    if (r.bad_count) {
      console.warn('导入被拒条目：', r.bad);
    }
    await loadBank();
  } catch (e) {
    toast(`导入失败：${e.message}`, true);
  } finally {
    input.value = '';        // 允许再次选同一个文件
  }
}

let bankTimer = null;
function debounceBank() {
  clearTimeout(bankTimer);
  bankTimer = setTimeout(() => bankSearch(), 260);
}

function bankPage(dir) {
  const next = bankState.offset + dir * BANK_PAGE;
  if (next < 0 || next >= bankState.total) return;
  bankState.offset = next;
  return loadBank();
}

async function loadBank() {
  const bare = $('#bank-bareonly');
  const onlyBare = !!(bare && bare.checked);
  const qs = new URLSearchParams({ limit: String(BANK_PAGE), offset: String(bankState.offset), order: bankState.order });
  if (bankState.q) qs.set('q', bankState.q);
  if (onlyBare) qs.set('bare_only', 'true');
  let data;
  try {
    data = await api(`/api/bank?${qs}`);
  } catch (e) {
    toast(`题库加载失败：${e.message}`, true);
    return;
  }
  bankState.total = data.total || 0;
  renderBank(data, data.items || [], onlyBare);
}

function renderBank(data, items, onlyBare) {
  const cnt = $('#bank-count');
  if (cnt) cnt.textContent = `共 ${data.total || 0} 题`;
  const page = $('#bank-page');
  if (page) {
    const from = bankState.offset + 1;
    const to = Math.min(bankState.offset + BANK_PAGE, bankState.total);
    page.textContent = bankState.total ? `第 ${from}-${to} 条 / ${bankState.total}` : '没有匹配';
  }
  const table = $('#bank-table');
  if (!table) return;
  if (!items.length) {
    setHTML(table, `<div class="empty">${onlyBare ? '这一页没有裸答案条目' : '没有匹配的题'}</div>`);
    return;
  }
  const head = '<div class="rowh"><span>类型</span><span>题干</span><span>答案</span><span>来源</span><span></span></div>';
  const body = items.map((it) => {
    const opts = (it.options || []).map((o) => (typeof o === 'string'
      ? esc(o.slice(0, 40))
      : esc(`${o.letter || ''} ${o.text || ''}`.trim().slice(0, 40)))).join(' / ');
    const ans = String(it.answer ?? '');
    const shown = ans === 'true' ? '对' : ans === 'false' ? '错' : ans;
    return `<div class="row">
      <div><span class="tag mute">${esc(it.kind || '')}</span></div>
      <div class="stem bank-q">${esc(it.q || '')}${opts ? `<div class="opts">${opts}</div>` : ''}</div>
      <div class="ans bank-ans" title="${esc(ans)}"><i class="cl cl-inline">答案</i><span class="${it.bare ? 'warn' : 'right'}">${esc(shown)}</span></div>
      <div class="src bank-src" title="${esc(it.src || '')}"><i class="cl cl-inline">来源</i>${esc(it.src || '-')}</div>
      <div class="acts"><button class="tiny danger" data-key="${esc(it.key)}" data-busy="bank:${esc(it.key)}" onclick="delBank(this)">${ic('trash')}删除</button></div>
    </div>`;
  }).join('');
  setHTML(table, head + body);
}

function delBank(btn) {
  const key = btn.dataset.key;
  if (!confirm('从题库删掉这条？')) return;
  return runAction('删除题库条目', async () => {
    const r = await api('/api/bank/delete', { method: 'POST', body: { keys: [key] } });
    toast(`已删 ${r.deleted} 条`);
  }, null, `bank:${key}`).finally(() => loadBank());
}

function dropBare() {
  const b = (cache.stats || {}).bank || {};
  if (!confirm(`清掉题库里所有裸字母答案的条目（当前 ${b.bare || 0} 条）？`)) return;
  return runAction('清理裸答案', async () => {
    const r = await api('/api/bank/drop-bare', { method: 'POST' });
    toast(`已清 ${r.deleted} 条`);
  }).finally(() => loadBank());
}

/* ---------------------------------------------------------------- 号池 */
function renderPool() {
  const p = cache.pool; if (!p) return;
  const rows = p.accounts || [];
  const st = p.stats || {};
  const spent = st.quota_spent_today || 0;
  $('#pool-hint').textContent = `共用 ${st.used_today || 0} 次 · 租借 ${st.inflight || 0}` +
    (spent ? ` · ${spent} 个号今日额度已用尽` : '');
  const head = '<div class="rowh"><span>#</span><span>备注</span><span>状态</span><span>今日额度</span><span>今日</span>'
    + '<span>冷却至</span><span>成功/失败</span><span>最近使用</span><span></span></div>';
  setHTML($('#pool-table'), rows.length ? head + rows.map((a) => `<div class="row">
      <div class="rh">
        <span class="idx">${a.id}</span>
        <span class="nm"><button class="lbl-edit" data-cur="${esc(a.label)}" data-busy="label:pool:${a.id}"
                onclick="editLabel('pool', ${a.id}, this.dataset.cur)"
                title="点一下改备注">${esc(a.label)}${ic('pencil')}</button>${a.uname ? ` <small>${esc(a.uname)}</small>` : ''}</span>
        ${pill(a.status)}
      </div>
      <div class="kvs">
        <span class="kv"><i class="cl">额度</i>${quotaCell(a)}</span>
        <span class="kv"><i class="cl">今日</i><span class="num">${a.daily_used}</span></span>
        <span class="kv"><i class="cl">冷却至</i><span class="num">${a.cooldown_until > 0 ? fmtShort(a.cooldown_until) : '-'}</span></span>
        <span class="kv"><i class="cl">成功/失败</i><span class="num">${a.ok_count}/${a.fail_count}</span></span>
        <span class="kv"><i class="cl">最近</i><span class="num">${a.last_used_at ? fmtShort(a.last_used_at) : '未使用'}</span></span>
      </div>
      <div class="acts">
        <button class="tiny" data-busy="probe:${a.id}" onclick="probe(${a.id})">${ic('activity')}测活</button>
        <button class="tiny" data-busy="useb:${a.id}" onclick="useInBrowser(${a.id})">${ic('ext')}用于浏览器</button>
        <button class="tiny" data-busy="reset:${a.id}" onclick="resetPool(${a.id})">${ic('rotate')}重置</button>
        <button class="tiny danger" data-busy="delpool:${a.id}" onclick="delPool(${a.id})">${ic('trash')}删除</button>
      </div>
    </div>`).join('') : '<div class="empty">号池是空的。点「添加账号」加一个。</div>');
}

// 「今日额度」单元格：只有服务端亲口回的 4002 才算用尽。
// energy 是占位值，单独放在 title 里当参考，不再当成剩余次数展示。
function quotaCell(a) {
  if (a.quota_spent_today) return '<span class="warn">已用尽</span>';
  const ref = a.energy >= 0 ? `（服务端自报 ${a.energy}，仅供参考）` : '';
  return `<span title="服务端没回过 4002${ref}">可借</span>`;
}

/* ---------------------------------------------------------------- 学习者 */
function scanEstimate(id) {
  const rows = (cache.courses || []).filter(c => c.learner_id === Number(id));
  if (!rows.length) return '预计用时待定';
  const count = rows.filter(c => !Number(c.closed) && !Number(c.hidden)).length;
  // 实测每门约 8 秒，另计打开课程列表的时间。
  const seconds = 12 + count * 8;
  return seconds < 60 ? '预计约 ' + seconds + ' 秒' : '预计约 ' + Math.ceil(seconds / 60) + ' 分钟';
}

function renderLearners() {
  const rows = cache.learners || [];
  const head = '<div class="rowh"><span>#</span><span>备注</span><span>平台</span><span>Cookie</span><span>课程</span><span>上次扫描</span><span></span></div>';
  setHTML($('#learner-table'), rows.length ? head + rows.map((l) => `<div class="row">
      <div class="rh">
        <span class="idx">${l.id}</span>
        <span class="nm"><button class="lbl-edit" data-cur="${esc(l.label)}" data-busy="label:learner:${l.id}"
                onclick="editLabel('learner', ${l.id}, this.dataset.cur)"
                title="点一下改备注">${esc(l.label)}${ic('pencil')}</button></span>
      </div>
      <div class="kvs">
        <span class="kv"><i class="cl">平台</i>${esc(l.platform)}</span>
        <span class="kv clip"><i class="cl">Cookie</i><span class="muted clip">${l.cookie_count || 0} 条：${esc((l.cookie_names || []).slice(0, 4).join(', '))}</span></span>
        <span class="kv"><i class="cl">课程</i><span class="num">${l.course_count || 0}</span></span>
        <span class="kv"><i class="cl">上次扫描</i><span class="num">${l.scanned_at ? fmtShort(l.scanned_at) : '未扫描'}</span></span>
      </div>
      <div class="acts">
        <button class="tiny" data-scan-id="${l.id}" onclick="scanLearner(${l.id}, this)">${ic('scan')}扫描课程</button>
        <small data-scan-eta="${l.id}" title="按上次可见的未结课课程数估算总用时，实际以本次扫描为准">${scanEstimate(l.id)}</small>
        <button class="tiny" data-busy="browse:${l.id}" onclick="openCourseWindow(${l.id})">${ic('monitor')}打开浏览器</button>
        <button class="tiny danger" data-busy="dellearner:${l.id}" onclick="delLearner(${l.id})">${ic('trash')}删除</button>
      </div>
    </div>`).join('') : '<div class="empty">还没有学习者。点「添加学习者」登录一个学习通账号。</div>');
  paintScanButtons();
  if (rows.length && currentTab === 'learners' && document.querySelectorAll('button[data-scan-id]').length) syncScanStatus();
}

/* ---------------------------------------------------------------- 课程
   选择学习者 / 搜索 / 两个筛选放在同一个模块里，状态记在 DOM 上，
   切页和自动刷新都不会丢；学习者和两个筛选开关另外存在 localStorage，刷新网页也在。 */
const COURSE_UI_KEY = 'brushctl_course_ui';
function loadCourseUi() {
  try { return JSON.parse(localStorage.getItem(COURSE_UI_KEY) || '{}') || {}; } catch { return {}; }
}
function saveCourseUi() {
  try {
    localStorage.setItem(COURSE_UI_KEY, JSON.stringify({
      owner: $('#course-owner')?.value || '',
      closed: !!$('#show-closed')?.checked,
      hidden: !!$('#show-hidden')?.checked,
    }));
  } catch { /* 隐私模式忽略 */ }
}
function courseFilterChanged() { saveCourseUi(); renderCourses(); }

function pickCourses(id) {
  const owner = $('#course-owner');
  owner.value = String(id);
  $('#find-course').value = '';
  saveCourseUi();
  renderCourses();
}

function renderCourses() {
  for (const el of document.querySelectorAll('[data-scan-eta]')) {
    el.textContent = scanEstimate(el.dataset.scanEta);
  }
  const all = cache.courses || [];
  const showClosed = $('#show-closed') && $('#show-closed').checked;
  const showHidden = $('#show-hidden') && $('#show-hidden').checked;
  // 两种隐藏是分开的：closed = 扫描时判定「课程已结束」；hidden = 用户自己点掉的
  const owner = $('#course-owner');
  const names = new Map((cache.learners || []).map(l => [String(l.id), l.label || '#' + l.id]));
  for (const c of all) if (!names.has(String(c.learner_id))) names.set(String(c.learner_id), c.learner_label || '#' + c.learner_id);
  if (owner && owner.tagName === 'SELECT' && document.activeElement !== owner) {
    const opts = [...names].map(([id,label]) => '<option value="' + esc(id) + '">' + esc(label) + '</option>').join('');
    if (owner.dataset.opts !== opts) {
      const old = owner.value || String(loadCourseUi().owner || '');
      owner.innerHTML = opts; owner.dataset.opts = opts;
      if (names.has(old)) owner.value = old;
      else $('#find-course').value = '';
    }
  }
  const scoped = owner?.value ? all.filter(c => String(c.learner_id) === owner.value) : all;
  const query = ($('#find-course')?.value || '').trim().toLowerCase();
  const rows = scoped.filter((c) => (showClosed || !c.closed) && (showHidden || !c.hidden)
    && (!query || String(c.name || '').toLowerCase().includes(query)));
  const closedN = scoped.filter((c) => c.closed && !c.hidden).length;
  const hiddenN = scoped.filter((c) => c.hidden).length;
  const notes = [];
  if (closedN && !showClosed) notes.push(`已结课 ${closedN}`);
  if (hiddenN && !showHidden) notes.push(`手动隐藏 ${hiddenN}`);
  $('#course-count').textContent = `${rows.length} 门`
    + (notes.length ? ` · 收起 ${notes.join(' / ')}` : '');

  const box = $('#course-groups');
  if (!box) return;
  if (!rows.length) {
    const msg = !names.size
      ? `<div class="empty">${ic('users')}还没有学习者<br><button onclick="selectTab('learners')">去添加学习者</button></div>`
      : scoped.length && !query ? '<div class="empty">当前筛选下没有课程</div>'
      : query ? '<div class="empty">没有匹配的课程</div>'
      : `<div class="empty">${ic('scan')}这个学习者还没有扫描过课程<br><button onclick="selectTab('learners')">去学习者页扫描</button></div>`;
    setHTML(box, msg);
    coursesSig = '';
    return;
  }

  // 数据没变就别重建 DOM：重建会丢掉 <details> 的展开状态、也打断正在点的按钮
  // 签名里必须带任务点进度 —— 否则刚扫到的新进度不会刷新（界面还显示旧的 0%）
  const sig = `${showClosed ? 1 : 0}${showHidden ? 1 : 0}|` + rows.map((c) =>
    `${c.id}.${c.hidden || 0}.${c.closed || 0}.${c.chapter_count || 0}` +
    `.${c.work_count}|${c.exam_count}|${c.scanned_at || 0}.${c.learner_label || ''}.${c.name.length}` +
    `.${c.job_done || 0}/${c.job_total || 0}.${c.job_scanned || 0}.${JSON.stringify(c.detail)}`
  ).join(',');
  if (sig === coursesSig) return;
  coursesSig = sig;

  // 每门课的完成比例（0~1）；没有任务点统计的排最后（-1）。
  const coursePct = (c) => {
    const total = Number(c.job_total) || 0;
    if (!total) return -1;
    const pct = Number(c.job_percent);
    if (Number.isFinite(pct) && pct > 0) return pct / 100;
    return (Number(c.job_done) || 0) / total;
  };
  rows.sort((a, b) => coursePct(b) - coursePct(a));
  setHTML(box, `<div class="rows g-course">
      <div class="rowh"><span>课程</span><span>任务点 / 章节进度</span><span>作业</span><span>考试</span><span></span></div>
      ${rows.map((c) => {
        const sub = [c.teacher, c.chapter_count ? `${c.chapter_count} 节` : ''].filter(Boolean).map(esc).join(' · ');
        return `<div class="row course${c.hidden ? ' is-hidden' : ''}">
        <div><div class="cname">${esc(c.name)}${c.closed ? ' <span class="tag mute">已结课</span>' : ''}${c.hidden ? ' <span class="tag mute">已隐藏</span>' : ''}</div>${sub ? `<div class="csub">${sub}</div>` : ''}</div>
        <div class="cprog">${courseProgress(c)}</div>
        <div class="cmeta">
          <span class="as"><i class="cl">作业</i>${assessmentTag(c, 'work')}</span>
          <span class="as"><i class="cl">考试</i>${assessmentTag(c, 'exam')}</span>
          <span class="acts">
            <button class="tiny primary" data-busy="brushq:${c.id}" onclick="quickBrush(${c.id}, ${c.learner_id})">${ic('play')}刷这门</button>
            <button class="tiny" data-busy="hide:${c.id}" onclick="hideCourse(${c.id}, ${c.hidden ? 0 : 1})">${ic(c.hidden ? 'eye' : 'eye-off')}${c.hidden ? '取消隐藏' : '隐藏'}</button>
          </span>
        </div>
      </div>`; }).join('')}
      </div>`);
}

function courseDetail(c) {
  try { return typeof c.detail === 'string' ? JSON.parse(c.detail) || {} : c.detail || {}; }
  catch { return {}; }
}
/* 作业 / 考试状态：返回 {text, tone}，tone 决定标签颜色 */
function assessmentInfo(c, key) {
  const s = courseDetail(c)[key];
  const label = key === 'work' ? '作业' : '考试';
  if (s?.has_future && s.total == null) return { text: '有未开放' + label + '（总数未核实）', tone: 'mute' };
  if (!s?.checked) return { text: '未核实', tone: 'mute' };
  if (!Number.isInteger(s.total) || !Number.isInteger(s.done)) return { text: s.failed ? '读取失败' : '未核实', tone: s.failed ? 'err' : 'mute' };
  const prefix = s.stale ? '上次结果：' : '';
  if (!s.total) return { text: prefix + '无' + label, tone: 'mute' };
  if (s.future === s.total) return { text: prefix + '未开放（' + s.total + '）', tone: 'mute' };
  const future = s.future ? '（未开放 ' + Number(s.future) + '）' : '';
  return {
    text: prefix + s.done + '/' + s.total + (s.done === s.total ? ' 已完成' : ' 未完成') + future,
    tone: s.done === s.total ? 'ok' : 'warn',
  };
}
function assessmentCell(c, key) { return assessmentInfo(c, key).text; }
function assessmentTag(c, key) {
  const a = assessmentInfo(c, key);
  return `<span class="tag ${a.tone}">${esc(a.text)}</span>`;
}
function courseProgress(c) {
  const d = courseDetail(c);
  if (d.progress_missing && d.chapters) return '<span class="jp-mute">章节 ' + d.chapters.map(Number).join('/') + '</span>';
  const total = Number(c.job_total) || 0;
  const done = Number(c.job_done) || 0;
  const pct = total ? Math.min(100, Number(c.job_percent) || Math.round(done * 100 / total)) : 0;
  const bar = total ? `<div class="bar${pct >= 100 ? ' ok' : ''}"><i style="width:${pct}%"></i></div>` : '';
  return bar + (d.progress_missing && c.job_scanned ? '<span class="jp-mute">上次结果：</span>' : '') + jobCell(c);
}

/* 任务点只采用平台统计。

   三种状态必须分开显示，否则会让人反复点「深扫」：
     job_scanned=0        → `-`      还没扫到
     job_scanned=1 且 0/0  → `无任务点` 平台侧确实没有（空壳/归档课）
     其余                 → `89/112 79%` */
function jobCell(c) {
  const scanned = Number(c.job_scanned) || 0;
  const total = Number(c.job_total) || 0;
  if (!scanned && !total) return '<span class="jp-mute">-</span>';
  if (scanned && !total) return '<span class="jp-mute">无任务点</span>';
  const done = Number(c.job_done) || 0;
  const pct = Number(c.job_percent) || Math.round(done * 100 / total);
  const cls = pct >= 100 ? 'jp-ok' : pct > 0 ? 'jp-warn' : 'jp-mute';
  return `<span class="${cls}">${done}/${total}</span>` +
    ` <span class="muted">${pct}%</span>`;
}

function hideCourse(id, hidden) {
  return runAction('更改课程可见性', async () => {
    await api(`/api/courses/${id}/hide?hidden=${hidden}`, { method: 'POST' });
    toast(hidden ? '这门课已隐藏（勾「显示已隐藏」可找回）' : '已取消隐藏');
  }, null, `hide:${id}`);
}

function quickBrush(courseId, learnerId) {
  return openTask('brush', learnerId, courseId);
}

function progressCell(t) {
  let p = null;
  try { p = t.progress ? JSON.parse(t.progress) : null; } catch { p = null; }
  if (!p || typeof p !== 'object') return `<span class="muted">${esc(String(t.progress || '').slice(0, 60))}</span>`;

  // 已结束：展示结果摘要，而不是一堆 JSON
  if (p.result && typeof p.result === 'object') {
    const r = p.result;
    if (Array.isArray(r.chapters)) {
      const ok = r.chapters.filter((c) => c.done || c.skipped === 'finished').length;
      const skip = r.chapters.filter((c) => c.skipped && c.skipped !== 'finished').length;
      const tail = r.chapters.length && r.chapters[r.chapters.length - 1].chapter;
      return `<div class="prog-txt"><span class="ok-dot"></span>完成 ${ok}/${r.chapters.length} 节` +
        `${skip ? ` · 跳过 ${skip}` : ''} · ${esc(r.course || '')} ${esc(String(r.rate || ''))}x` +
        `<div class="muted">最后一节：${esc(tail || '')}</div></div>`;
    }
    return `<span class="muted">${esc(JSON.stringify(r).slice(0, 90))}</span>`;
  }

  // 刷课进度：chapter + index/total + percent
  if (p.total && typeof p.percent === 'number') {
    const pct = Math.max(0, Math.min(100, p.percent));
    const head = p.chapter
      ? `${p.index}/${p.total} ${esc(p.chapter)}`
      : `${p.total} 节`;
    const sub = p.dur
      ? `${Math.round(p.t)}s / ${Math.round(p.dur)}s · ${p.rate || ''}x`
      : esc(p.stage || '');
    return `<div class="prog"><div class="bar"><i style="width:${pct}%"></i></div>
      <div class="prog-txt">${head}<span class="muted"> ${pct}% ${sub}</span></div></div>`;
  }
  const flat = Object.entries(p).map(([k, v]) =>
    `${k}=${typeof v === 'object' ? JSON.stringify(v).slice(0, 40) : v}`).join(' ');
  return `<span class="muted">${esc(flat).slice(0, 90)}</span>`;
}

/* 概览：按学习者显示大致进度（节数口径） */
function renderLearnerProgress() {
  const el = $('#learner-progress');
  const rows = cache.progress || [];
  if (!rows.length) {
    setHTML(el, `<div class="empty">还没有刷课任务。到「课程」页给学习者排一门课。<br><button onclick="selectTab('courses')">去课程页</button></div>`);
    return;
  }
  setHTML(el, rows.map((p) => {
    const cur = p.current;
    const pct = Math.max(0, Math.min(100, p.percent || 0));
    const head = cur
      ? `${esc(cur.course || '')} · ${cur.index}/${cur.total || '?'} 节 · ${pct}%` +
        (cur.stage ? ` <span class="muted">${esc(cur.stage)}</span>` : '')
      : (p.queue || []).length
        ? `排队 ${p.queue.length} 门，等槽位`
        : `已完成 ${p.done_tasks} 门`;
    return `<div class="lprog">
      <div class="lprog-head"><b>${esc(p.label)}</b>
        <span class="meta">${esc(p.platform)} · 课程 ${p.courses || 0} 门 · 已刷 ${p.done_tasks || 0} 门</span>
        <span class="lprog-num">${p.chapters_done || 0}/${p.chapters_total || 0} 节</span></div>
      <div class="bar"><i style="width:${pct}%"></i></div>
      <div class="prog-txt">${head}</div></div>`;
  }).join(''));
}

/* ---------------------------------------------------------------- 任务
   按学习者分组，一组一条队列（刷完一门自动下一门） */
const TASK_STATES = [['', '全部'], ['running', '运行中'], ['queued', '排队中'], ['blocked', '已阻塞'],
  ['failed', '失败'], ['done', '已完成'], ['cancelled', '已取消']];

function setTaskFilter(v) {
  $('#task-filter').value = v;
  renderTasks();
}

function renderTaskFilters() {
  const f = $('#task-filter').value;
  const all = cache.tasks || [];
  const n = (s) => s ? all.filter((t) => t.state === s).length : all.length;
  setHTML($('#task-filters'), TASK_STATES.map(([v, label]) =>
    `<button class="${v === f ? 'active' : ''}" aria-pressed="${v === f}" onclick="setTaskFilter('${v}')">${label} <b>${n(v)}</b></button>`).join(''));
}

function renderTasks() {
  const el = $('#task-groups');
  const scrollTop = el.scrollTop || 0;
  const f = $('#task-filter').value;
  renderTaskFilters();
  const rows = (cache.tasks || []).filter((t) => !f || t.state === f);
  if (!rows.length) {
    const sig = `empty:${f}`;
    if (sig !== tasksSig) {
      setHTML(el, `<div class="blk"><div class="empty">${ic('tasks')}${f ? '这个状态下没有任务' : '没有任务。点「新建任务」开始。'}</div></div>`);
      tasksSig = sig;
    }
    return;
  }
  const groups = new Map();
  rows.forEach((t) => {
    const k = t.learner_label || `#${t.learner_id}`;
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(t);
  });
  const act = (t) => ['queued', 'running', 'blocked'].includes(t.state);
  const order = (a, b) => {
    const aa = act(a), ab = act(b);
    if (aa !== ab) return aa ? -1 : 1;
    if (aa) return (a.queue_pos || 0) - (b.queue_pos || 0) || a.id - b.id;
    return b.id - a.id;
  };
  const sig = `${f}|` + rows.map((t) => `${t.id}.${t.state}.${t.queue_pos || 0}.${t.course_name || ''}.${t.progress || ''}.${t.last_error || ''}`).join('|');
  if (sig === tasksSig) return;
  tasksSig = sig;
  rememberOpen('#task-groups');

  const html = [...groups.entries()].map(([label, list]) => {
    list.sort(order);
    const run = list.filter((t) => t.state === 'running').length;
    const q = list.filter((t) => t.state === 'queued').length;
    const done = list.filter((t) => t.state === 'done').length;
    const cur = list.find((t) => t.state === 'running');
    const inside = list.map((t, i) => {
      const seq = act(t) && t.state !== 'blocked' ? (i + 1) : '';
      const move = t.state === 'queued'
        ? `<button class="tiny icon" data-busy="move:${t.id}" onclick="moveTask(${t.id},'up')" title="上移" aria-label="上移">${ic('up')}</button>` +
          `<button class="tiny icon" data-busy="move:${t.id}" onclick="moveTask(${t.id},'down')" title="下移" aria-label="下移">${ic('down')}</button>` : '';
      return `<div class="row task">
        <div class="rh">
          <span class="seq" title="队列位置">${seq}</span>
          <span class="idx">#${t.id}</span>
          <span class="nm" title="${esc(t.course_name || '')}">${esc((t.course_name || '—').slice(0, 26))}</span>
          ${pill(t.state)}
        </div>
        <div class="tprog">${progressCell(t)}</div>
        <div class="terr">${esc((t.last_error || '').slice(0, 50))}</div>
        <div class="acts">${move}<button class="tiny" onclick="showEvents(${t.id})">${ic('logs')}日志</button>
            ${['queued', 'running'].includes(t.state)
              ? `<button class="tiny" data-busy="cancel:${t.id}" onclick="cancelTask(${t.id})">${ic('ban')}取消</button>` : ''}
            ${['failed', 'blocked', 'cancelled'].includes(t.state)
              ? `<button class="tiny" data-busy="retry:${t.id}" onclick="retryTask(${t.id})">${ic('rotate')}重试</button>` : ''}
            ${t.state === 'running' ? '' : `<button class="tiny danger" data-busy="deltask:${t.id}" onclick="delTask(${t.id})">${ic('trash')}删除</button>`}</div>
      </div>`;
    }).join('');
    return `<details class="blk tg" data-key="task:${esc(label)}" ${openAttr(`task:${label}`, true)}>
      <summary>${ic('chev-r')}<b>${esc(label)}</b>
        <span class="sub">运行 ${run} · 排队 ${q} · 完成 ${done}` +
        `${cur && cur.course_name ? ` · 当前：${esc(cur.course_name.slice(0, 20))}` : ''}</span></summary>
      <div class="rows g-task">
        <div class="rowh"><span></span><span>#</span><span>课程</span><span>状态</span><span>进度</span><span>错误</span><span></span></div>
        ${inside}</div>
    </details>`;
  }).join('');
  setHTML(el, html);
  el.scrollTop = scrollTop;
}

/* ---------------------------------------------------------------- 日志
   两种看法：简洁（默认，一眼看出在刷哪一节）/ 详细（连过程事件和数据明细一起给） */
let logMode = 'brief';

function setLogMode(mode) {
  logMode = mode === 'full' ? 'full' : 'brief';
  $$('.logmode').forEach((b) => b.classList.toggle('active', b.dataset.mode === logMode));
  if (cache.logRows) renderLogRows('#logbox', cache.logRows);
}

function logModeReady() {
  $$('.logmode').forEach((b) => b.classList.toggle('active', b.dataset.mode === logMode));
}

/* 正在看某个任务的日志时，在工具栏显示「仅任务 #N ×」，点 × 回到全部日志 */
function updateLogScope() {
  const el = $('#log-scope');
  if (!el) return;
  el.hidden = logTaskId === null;
  el.innerHTML = logTaskId === null ? '' :
    `仅任务 #${Number(logTaskId)}<button type="button" onclick="selectTab('logs')" aria-label="查看全部日志" title="查看全部日志">${ic('x', 'sm')}</button>`;
}

function _logDataLine(e) {
  if (!e.data) return '';
  let raw;
  if (typeof e.data === 'string') {
    raw = e.data;
  } else {
    try { raw = JSON.stringify(e.data); } catch { raw = String(e.data); }
  }
  return `<div class="logdata">${esc(raw.slice(0, 1200))}</div>`;
}

/* 事件里的 data 可能是 JSON 字符串，也可能是对象；解不出来就返回 null。 */
function _logPayload(e) {
  const d = e && e.data;
  if (!d) return null;
  if (typeof d === 'object') return d;
  try { return JSON.parse(d); } catch { return null; }
}

const _mmss = (s) => {
  const n = Math.round(Number(s) || 0);
  return `${Math.floor(n / 60)}:${String(n % 60).padStart(2, '0')}`;
};

/* 把一条 progress 心跳显示成一行看得懂的话。
   为什么要它：简洁模式原来把 progress 全压掉，结果整段视频（几十分钟）
   一行日志都没有，看起来像卡死。现在每个章节留一行「播放中 4:32/15:12」。 */
function _progressLine(e, d) {
  if (!d) return e.message || '';
  const chap = d.chapter || '';
  const stage = d.stage || '播放中';
  const pct = Number.isFinite(Number(d.percent)) ? Math.round(Number(d.percent)) : null;
  let tail = '';
  if (Number(d.dur) > 0) tail = `${_mmss(d.t)}/${_mmss(d.dur)}`;
  const bits = [stage];
  if (tail) bits.push(tail);
  if (pct !== null) bits.push(`${pct}%`);
  return `${chap}${chap ? ' · ' : ''}${bits.join(' ')}`;
}

/* 日志时间：窄屏只显示 时:分:秒，宽屏前面带上月-日 */
function logStamp(ts) {
  if (!ts) return '-';
  const d = new Date(ts * 1000);
  return `<span class="ld">${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} </span>${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

function renderLogRows(target, rows, { overview = false } = {}) {
  let list = rows || [];
  if (target === '#logbox') cache.logRows = rows || [];
  const full = logMode === 'full';
  // 过程事件：debug 全是过程细节，progress 是 10% 一条的心跳。两者在「详细」
  // 里原样给，在「简洁」里要压 —— 但 progress 不能全压（见 _progressLine）。
  const noisy = (e) => e.level === 'debug';
  const beat = (e) => e.level === 'progress' || e.code === 'progress';
  if (overview) {
    // 概览永远简洁：只取非过程事件的最近 10 条
    const keep = list.filter((e) => !noisy(e) && !beat(e));
    list = (keep.length ? keep : list).slice(0, 10);
  } else if (!full) {
    // 简洁：丢掉 debug 与逐题明细，把同一节的进度心跳折叠成**一条**摘要。
    //
    // 注意 `/api/events` 是 `ORDER BY id DESC`，`list[0]` 是**最新**的一条。
    // 所以「每节留一条」要留**先遇到的那条**（= 该节最新的心跳），并且
    // 就地替换 message、就地留在原位 —— 不能挪到末尾，那会把最新的事件
    // 排到最旧的位置上。
    const seenChap = new Set();
    const kept = [];
    for (const e of list) {
      if (noisy(e)) continue;
      if (beat(e)) {
        const d = _logPayload(e);
        const key = (d && d.chapter) || e.message || '';
        if (seenChap.has(key)) continue;
        seenChap.add(key);
        kept.push({ ...e, message: _progressLine(e, d) });
        continue;
      }
      kept.push(e);
    }
    list = kept.length ? kept : list;
  }
  const box = $(target);
  if (!box) return;
  // 轮询会不停重画：贴底就继续贴底，翻上去看历史就停在原处，别把位置冲掉。
  // 首次渲染（或刚切到日志页）必须回到最上面 —— 用户要的是「从最早的一条读起」。
  const keepTop = box.scrollTop;
  const atBottom = box.scrollHeight - keepTop - box.clientHeight < 24;
  const firstPaint = box.dataset.pinned !== '1';
  const html = list.map((e) => {
    const lv = esc(e.level || 'info');
    const head = [e.task_id ? `#${e.task_id}` : '', e.slot !== null && e.slot !== undefined ? `slot${e.slot}` : '']
      .filter(Boolean).join(' ');
    const detail = (full && target === '#logbox') ? _logDataLine(e) : '';
    return `<div class="logline ${lv}">` +
      `<span class="lts" title="${esc(fmtTime(e.ts))}">${logStamp(e.ts)}</span>` +
      `<span class="ltag" title="${esc(head)}">${esc(head || '·')}</span>` +
      `<span class="lmsg">${esc(e.message)}</span>${detail}</div>`;
  }).join('') || `<div class="empty">${overview ? '暂无事件' : '暂无日志'}</div>`;
  if (firstPaint) {
    // 打开就在最上面。`/api/events` 是 `ORDER BY id DESC`，所以 DOM 第一条
    // 就是**最新**事件 —— 顶部＝最新，这才是"打开日志先看到正在发生什么"。
    paintNow(box, html);
    box.scrollTop = 0;
    box.dataset.pinned = '1';
    return;
  }
  // 内容没变就不动 DOM：用户正在选文字 / 滚动时不会被打断
  if (box._html === html || !setHTML(box, html)) return;
  if (atBottom) box.scrollTop = box.scrollHeight;
  else if (keepTop) box.scrollTop = keepTop;
}

/* 切到日志页时重置阅读位置，让每次进来都从最上面开始。 */
function resetLogScroll() {
  const box = $('#logbox');
  if (!box) return;
  box.dataset.pinned = '';
  box.scrollTop = 0;
}
const renderLog = (rows) => renderLogRows('#logbox', rows);
const renderTaskEvents = (rows) => renderLogRows('#logbox', rows);

/* ---------------------------------------------------------------- 号池操作 */
async function probe(id) {
  // 测活只检查 Cookie 是否有效。
  const key = `probe:${id}`;
  if (busy.has(key)) return;
  setBusy(key, true);
  toastBusy(`号 ${id} 测活中…`);
  try {
    const r = await api(`/api/pool/${id}/probe`, { method: 'POST' });
    const msg = r.message || (r.ok ? `号 ${id} 存活` : `号 ${id} 异常（errNo=${r.errNo}）`);
    toast(r.ok ? `✓ ${msg}` : msg, !r.ok);
  } catch (e) {
    toast(`测活失败：${e.message}`, true);
  }
  await refreshAfterAction();
  setBusy(key, false);
}

/* 统一的「做一件事」：按 key 防重复点击；操作和随后的刷新都结束后才解除禁用。 */
async function runAction(label, action, onError, key) {
  if (key && busy.has(key)) return;
  if (key) setBusy(key, true);
  let failure = '';
  try { await action(); }
  catch (e) { failure = onError?.(e) || `${label}失败：${e.message}`; }
  finally {
    await refreshAfterAction();
    if (key) setBusy(key, false);
    if (failure) toast(failure, true);
  }
}

/* 远程浏览器：把学习者的课程页面截图送到这里，点击 / 滑动 / 输入再转给后端。
   手机触摸和电脑鼠标共用 pointer 事件；滑动 = 滚动页面，轻点 = 点击。 */
async function openCourseWindow(id) {
  if (document.querySelector('#course-window')) return;
  const key = `browse:${id}`;
  setBusy(key, true);
  const d = document.createElement('dialog');
  d.id = 'course-window';
  d.className = 'rb';
  d.innerHTML = '<div class="rb-bar">'
    + '<button data-cmd="home">全部课程</button><button data-cmd="back">返回</button>'
    + '<button data-cmd="text">输入</button><button data-cmd="Enter">回车</button><button data-cmd="Backspace">退格</button>'
    + '<span class="rb-status">正在打开浏览器…</span><button data-cmd="close">关闭</button></div>'
    + '<div class="rb-stage"><img draggable="false" alt="课程画面，可点击或滑动"></div>';
  document.body.append(d); d.showModal();
  document.activeElement?.blur?.();
  document.body.classList.add('modal-open');
  const img = d.querySelector('img'), status = d.querySelector('.rb-status');
  let path, timer, busyNow = false, start, moved, lastMove = 0;
  const queue = [];
  function stop() {
    clearTimeout(timer); d.remove();
    document.body.classList.remove('modal-open');
    setBusy(key, false);
    if (path) api(path + '/close', {method:'POST'}).catch(() => {});
  }
  d.onclose = stop;
  async function pump() {
    if (!path || busyNow || !d.isConnected) return;
    clearTimeout(timer); busyNow = true;
    try {
      const r = await api(path + '/screen', {body:queue.shift() || {}, timeoutMs:16000});
      if (r.image) img.src = 'data:image/jpeg;base64,' + r.image;
      status.textContent = r.message || '正在加载全部课程…';
      if (r.status === 'closed') { toast(r.message,true); d.close(); return; }
    } catch (e) { status.textContent = e.message; }
    finally { busyNow = false; }
    if (d.isConnected) timer = setTimeout(pump, queue.length ? 0 : document.hidden ? 5000 : 550);
  }
  function send(op, args = {}) {
    if (!path || queue.length > 15) return;
    if (op === 'scroll' && queue.at(-1)?.op === op) queue.at(-1).dy += args.dy;
    else queue.push({op, ...args});
    pump();
  }
  d.onclick = e => {
    const op = e.target.closest?.('[data-cmd]')?.dataset.cmd;
    if (!op) return;
    if (op === 'close') return d.close();
    if (op === 'text') { const text = prompt('输入到当前选中的输入框'); if (text) send(op,{text}); }
    else if (op === 'Enter' || op === 'Backspace') send('key',{key:op});
    else send(op);
  };
  function point(e) {
    const r = img.getBoundingClientRect();
    return {x:Math.round((e.clientX-r.left)*1200/r.width), y:Math.round((e.clientY-r.top)*780/r.height)};
  }
  img.onpointerdown = e => { img.setPointerCapture(e.pointerId); start = point(e); moved = false; };
  img.onpointermove = e => {
    const p = point(e);
    if (start && Math.abs(start.y-p.y)>9) { send('scroll',{...start,dy:start.y-p.y}); moved = true; start = p; }
    else if (!start && !busyNow && Date.now()-lastMove>300) { lastMove=Date.now(); send('move',p); }
  };
  img.onpointerup = e => { if (start && !moved) send('click',point(e)); start=null; };
  img.onpointercancel = () => { start=null; };
  img.onwheel = e => { e.preventDefault(); send('scroll',{...point(e),dy:e.deltaY}); };
  try {
    const r = await api('/api/learners/' + id + '/browse',{method:'POST'});
    if (!r.ok) throw Error(r.message.split('要强行')[0]);
    path = '/api/browse/' + r.sid;
    if (!d.isConnected) return stop();
    pump();
  } catch (e) { toast(e.message,true); d.close(); }
}

/* 把号池里的某个号设为「打开浏览器」时用的身份。
   插件面板读的是 /dxapp/pc/userinfo，网关会用它去上游真查一次身份；
   下次开窗口时这个号的 Cookie 也会被播进浏览器，直接打开搜题酱就是登录态。 */
function useInBrowser(id) {
  return runAction('设为浏览器账号', async () => {
    const r = await api(`/api/pool/${id}/browser-login`, { method: 'POST' });
    toast(r?.notice || '已设为浏览器账号（重开窗口生效）', true);
  }, null, `useb:${id}`);
}

function refreshAfterAction() {
  if (currentTab !== 'settings') return refresh();
}

/* 改备注名：点「备注」那一格就能改，只改本地面板的名字，不动平台账号。 */
async function editLabel(kind, id, cur) {
  const next = prompt('改备注名（自己看得懂就行，最多 40 字）', cur || '');
  if (next === null) return;
  const name = String(next).trim();
  if (!name || name === cur) return;
  const path = kind === 'pool' ? `/api/pool/${id}` : `/api/learners/${id}`;
  const key = `label:${kind}:${id}`;
  setBusy(key, true);
  try {
    await api(path, { method: 'PATCH', body: { label: name } });
    toast('备注已改为「' + name + '」');
    await refreshAfterAction();
  } catch (e) {
    toast('改名失败：' + String(e.message), true);
  } finally { setBusy(key, false); }
}

function resetPool(id) {
  return runAction('重置账号', async () => {
    const r = await api(`/api/pool/${id}/reset`, { method: 'POST' });
    toast(r?.notice || '已重置', !!r?.notice);
  }, null, `reset:${id}`);
}
function delPool(id) {
  if (!confirm(`删除号池账号 #${id}？`)) return;
  return runAction('删除账号', async () => {
    await api(`/api/pool/${id}`, { method: 'DELETE' });
    toast('已删除');
  }, null, `delpool:${id}`);
}

function delLearner(id) {
  if (!confirm(`删除学习者 #${id}？它的 Cookie 和已扫描的课程会一起删掉。`)) return;
  return runAction('删除学习者', async () => {
    await api(`/api/learners/${id}`, { method: 'DELETE' });
    toast('已删除');
  }, (e) => e.status === 409 ? `学习者未删除。${e.message}` : null, `dellearner:${id}`);
}

/* ---------------------------------------------------------------- 任务操作 */
function cancelTask(id) {
  return runAction('取消任务', async () => {
    const r = await api(`/api/tasks/${id}/cancel`, { method: 'POST' });
    toast(r.stopped ? `任务 #${id} 已取消，正在关闭浏览器` : `任务 #${id} 已取消`);
  }, null, `cancel:${id}`);
}
function retryTask(id) {
  return runAction('重试任务', async () => {
    await api(`/api/tasks/${id}/retry`, { method: 'POST' });
    toast('已重新入队');
  }, null, `retry:${id}`);
}
function moveTask(id, dir) {
  return runAction('调整队列', () => api(`/api/tasks/${id}/move?dir=${dir}`, { method: 'POST' }), null, `move:${id}`);
}
function delTask(id) {
  if (!confirm(`删除任务 #${id}？事件记录一起删掉。`)) return;
  return runAction('删除任务', async () => {
    await api(`/api/tasks/${id}`, { method: 'DELETE' });
    toast('已删除');
  }, null, `deltask:${id}`);
}

function showEvents(id) {
  return selectTab('logs', id);
}

/* ---------------------------------------------------------------- 弹窗 */
let modalRequest = 0;
let modalData = null;
const metadata = new Map();

function loadMetadata(path) {
  if (!metadata.has(path)) {
    metadata.set(path, api(path).catch((e) => {
      metadata.delete(path);
      throw e;
    }));
  }
  return metadata.get(path);
}

async function prepareModal(load, render) {
  const request = ++modalRequest;
  try {
    const data = await load();
    if (request === modalRequest) render(data);
  } catch (e) {
    if (request === modalRequest) toast(`加载弹窗失败：${e.message}`, true);
  }
}

/* 弹窗开着时锁住背后页面的滚动，手机上不会滑穿 */
function syncModalOpen() {
  const any = $$('.modal.open').length > 0 || !!document.querySelector('#course-window');
  document.body?.classList?.toggle('modal-open', any);
}
function showModal(sel) {
  const m = $(sel);
  m.classList.add('open');
  syncModalOpen();
}

// 弹窗：Esc 关掉，点遮罩空白处也关掉（点内容不关）
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  if (!$('#more-menu')?.hidden) { toggleMore(false); return; }
  if (!$$('.modal.open').length) return;
  e.preventDefault();
  closeModal();
});

function closeModal() {
  ++modalRequest;
  $$('.modal').forEach((m) => m.classList.remove('open'));
  clearTimeout(loginTimer);
  loginTimer = null;
  loginSid = null;
  modalData = null;
  clearScanLog();
  syncModalOpen();
}

function fillPlatformSelect(sel, platforms, only) {
  sel.innerHTML = Object.entries(platforms)
    .filter(([k]) => !only || only.includes(k))
    .map(([k, v]) => `<option value="${k}">${esc(v.name)}${v.target === 'pool' ? '（号池）' : '（学习者）'}</option>`)
    .join('');
}

let loginSid = null, loginTimer = null, loginPollGeneration = 0, loginQrAt = 0;

function openLogin(platform) {
  return prepareModal(() => loadMetadata('/api/login/platforms'), (platforms) => {
    closeModal();
    renderLogin(platform, platforms);
  });
}

function renderLogin(platform, platforms) {
  const spec = platforms[platform] || {};
  const qr = spec.mode === 'qr';
  const canPwd = !!spec.password_login;
  $('#login-title').textContent = qr ? '扫码添加账号' : '登录并抓取 Cookie';
  $('#login-platform-row').style.display = qr ? 'none' : '';
  fillPlatformSelect($('#login-platform'), platforms, ['dx', 'chaoxing', 'zhihuishu', 'welearn', 'ouchn']);
  $('#login-platform').value = platform || 'dx';
  $('#login-label').value = '';
  $('#login-status').textContent = '等待开始…';
  // 提示文案按平台来 —— 原来写死「大学搜题酱」，学习通也显示那句，会扫错 App。
  $('#login-qr-tip').textContent = spec.qr_tip || '';
  $('#login-qr-tip').hidden = !spec.qr_tip;
  $('#login-desc').textContent = qr
    ? (canPwd
        ? '扫码，或者填下面的手机号+密码。两种都可以，登录成功后不会弹浏览器。'
        : '点「生成二维码」，用手机 App 扫一下就算登录，扫完自动进号池，不会弹出浏览器。')
    : '窗口里登录网课平台，识别到登录态后自动抓取。';
  // 支持密码登录的平台才显示那两个框 + 独立的「账号密码登录」按钮。
  // 不做成「填了就自动走密码」—— 那样界面上只有一个按钮，用户看不出
  // 还有第二种登录方式（2026-12-11 用户反馈「但是只有一个扫码登录按钮啊」）。
  $('#login-pwd-box').hidden = !canPwd;
  $('#btn-login-pwd').hidden = !canPwd;
  $('#login-account').value = '';
  $('#login-password').value = '';
  $('#login-qr-box').hidden = true;
  $('#login-qr').removeAttribute('src');
  $('#btn-login-start').textContent = qr ? (canPwd ? '扫码登录' : '生成二维码')
                                         : '打开登录窗口';
  $('#btn-login-capture').hidden = qr;
  $('#btn-login-save').hidden = qr;
  showModal('#modal-login');
  ['#btn-login-capture', '#btn-login-save'].forEach((s) => ($(s).disabled = true));
}

async function startLogin() {
  const platform = $('#login-platform').value;
  const label = $('#login-label').value.trim() || `${platform}_${Date.now() % 10000}`;
  const btn = $('#btn-login-start');
  if (btn.disabled) return;
  btn.disabled = true; btn.classList.add('is-busy');
  try {
    const s = await api('/api/login/start', { body: { platform, label } });
    loginSid = s.sid;
    loginQrAt = s.qr_at || 0;
    // 同一账号的会话还活着时后端直接复用，不会再开第二个浏览器（同一档案开
    // 第二个会把 about:blank 顶到前台，登录页一个字都收不到）。
    if (s.mode === 'qr') {
      $('#login-qr-box').hidden = false;
      // 刚点下去时后端还在 headless 里开页面，图还没好；有 qr_at 才去取，
      // 否则就等 pollLogin 拿到第一张码。
      if (s.qr_at) showQr(s.sid);
      $('#login-status').textContent = s.reused
        ? '这个账号已经有一张二维码在等扫码，直接用下面这张'
        : '正在生成二维码…';
    } else {
      $('#login-status').textContent = s.reused
        ? '这个账号的登录窗口已经开着，已切到前台，直接在里面登录即可…'
        : '窗口已打开，请完成登录…';
      $('#btn-login-capture').disabled = false;
    }
    clearTimeout(loginTimer);
    ++loginPollGeneration;
    loginTimer = setTimeout(pollLogin, s.reused ? 0 : 1200);
  } catch (e) { toast(String(e.message), true); }
  finally { btn.disabled = false; btn.classList.remove('is-busy'); }
}

/* 账号密码登录：独立的按钮，只对支持 password_login 的平台显示。
   和扫码是两条不同的后端路径（填表 + 点页面自己的登录按钮），
   所以不合并成一个按钮 —— 合并之后用户只看到一个按钮，看不出还有另一种方式。 */
async function startLoginPwd() {
  const platform = $('#login-platform').value;
  const label = $('#login-label').value.trim() || `${platform}_${Date.now() % 10000}`;
  const account = ($('#login-account')?.value || '').trim();
  const password = ($('#login-password')?.value || '');
  if (!account || !password) { toast('先填手机号和密码', true); return; }
  const btn = $('#btn-login-pwd');
  if (btn.disabled) return;
  btn.disabled = true; btn.classList.add('is-busy');
  try {
    const s = await api('/api/login/start', { body: { platform, label, account, password } });
    loginSid = s.sid;
    loginQrAt = 0;
    // 密码交出去就别留在输入框里
    if ($('#login-password')) $('#login-password').value = '';
    $('#login-qr-box').hidden = true;
    $('#login-status').textContent = s.reused
      ? '这个账号的登录已经开着，正在等结果…'
      : '正在用账号密码登录…';
    clearTimeout(loginTimer);
    ++loginPollGeneration;
    loginTimer = setTimeout(pollLogin, s.reused ? 0 : 1500);
  } catch (e) { toast(String(e.message), true); }
  finally { btn.disabled = false; btn.classList.remove('is-busy'); }
}

// 二维码每次都带版本号取，浏览器缓存不会把旧图留在屏幕上。
// 刚点「生成二维码」时后端还在打开页面，图可能还没好（404），所以要重试。
function showQr(sid, tries) {
  const img = $('#login-qr');
  const n = tries || 0;
  img.onerror = () => {
    if (n < 20 && sid === loginSid) setTimeout(() => showQr(sid, n + 1), 700);
  };
  // token 模式必须把口令拼进 URL：<img src> 发不了自定义头，拿不到 X-Brush-Token。
  const q = new URLSearchParams({ t: String(Date.now()) });
  if (TOKEN) q.set('token', TOKEN);
  img.src = `/api/login/${encodeURIComponent(sid)}/qr?${q.toString()}`;
}

async function refreshQr(btn) {
  if (!loginSid) return;
  if (btn) { btn.disabled = true; btn.classList.add('is-busy'); }
  try {
    const r = await api(`/api/login/${loginSid}/refresh-qr`, { method: 'POST' });
    loginQrAt = r.qr_at || 0;
    showQr(loginSid);
    $('#login-status').textContent = `[${r.status}] ${r.message}`;
    if (!r.ok) toast(r.message, true);
  } catch (e) { toast(String(e.message), true); }
  finally { if (btn) { btn.disabled = false; btn.classList.remove('is-busy'); } }
}

async function pollLogin() {
  if (!loginSid) return;
  const sid = loginSid, generation = loginPollGeneration;
  try {
    const s = await api(`/api/login/${sid}`);
    if (sid !== loginSid || generation !== loginPollGeneration) return;
    $('#login-status').textContent = `[${s.status}] ${s.message}` +
      `　Cookie ${s.cookie_count} 条　${s.alive_seconds}s`;
    if (s.mode === 'qr') {
      if (s.qr_at && s.qr_at !== loginQrAt) { loginQrAt = s.qr_at; showQr(sid); }
      if (s.status === 'captured') {
        clearTimeout(loginTimer);
        $('#login-qr-box').hidden = true;
        if (s.added) {
          toast(`✓ 已加入号池 #${s.added}（${s.cookie_count} 条 Cookie）`);
          setTimeout(() => { closeModal(); refresh(); }, 900);
        }
        return;
      }
    } else if (s.status === 'captured' || s.cookie_count > 0) {
      $('#btn-login-save').disabled = false;
    }
    if (s.status === 'error' || s.status === 'closed') clearTimeout(loginTimer);
    else loginTimer = setTimeout(pollLogin, 1500);
  } catch (e) { if (sid === loginSid && generation === loginPollGeneration) clearTimeout(loginTimer); }
}

async function captureLogin() {
  const btn = $('#btn-login-capture');
  btn.disabled = true; btn.textContent = '抓取中…'; btn.classList.add('is-busy');
  try {
    const s = await api(`/api/login/${loginSid}/capture`, { method: 'POST' });
    $('#login-status').textContent = `[${s.status}] ${s.message}`;
    $('#btn-login-save').disabled = s.status !== 'captured';
    if (s.status === 'captured') {
      toast(`已抓到 ${s.cookie_count} 条 Cookie，含登录态 ${s.marker || 'DXUSS'} — 可以入库了`);
    } else {
      toast(`${s.message}（${s.cookie_count} 条）`, true);
    }
  } catch (e) { toast(String(e.message), true); }
  finally { btn.disabled = false; btn.textContent = '抓取 Cookie'; btn.classList.remove('is-busy'); }
}

async function saveLogin() {
  if (saveLogin.pending) return; saveLogin.pending = true;
  const button = $('#btn-login-save'); button.disabled = true; button.classList.add('is-busy');
  const label = $('#login-label').value.trim() || 'acc';
  try {
    const r = await api(`/api/login/${loginSid}/save`, { body: { label } });
    toast(r.target === 'pool' ? `号池新增 #${r.id}（${r.cookies} 条 Cookie）`
                              : `学习者新增 #${r.id}`);
    await api(`/api/login/${loginSid}/close`, { method: 'POST' });
    clearTimeout(loginTimer); loginSid = null;
    closeModal();
    await refreshAfterAction();
  } catch (e) { toast(String(e.message), true); }
  finally { saveLogin.pending = false; button.disabled = false; button.classList.remove('is-busy'); }
}

function openPaste(kind) {
  return prepareModal(() => kind === 'pool' ? {} : loadMetadata('/api/login/platforms'), (platforms) => {
    closeModal();
    renderPaste(kind, platforms);
  });
}

function renderPaste(kind, platforms) {
  $('#paste-title').textContent = kind === 'pool' ? '粘贴搜题酱 Cookie' : '粘贴平台 Cookie';
  $('#paste-platform-row').style.display = kind === 'pool' ? 'none' : '';
  fillPlatformSelect($('#paste-platform'), platforms, ['chaoxing', 'zhihuishu', 'welearn', 'ouchn']);
  $('#paste-cookie').value = '';
  $('#paste-label').value = '';
  $('#modal-paste').dataset.kind = kind;
  showModal('#modal-paste');
}

async function submitPaste() {
  if (submitPaste.pending) return; submitPaste.pending = true;
  const button = $('#modal-paste .actions .primary'); button.disabled = true; button.classList.add('is-busy');
  const kind = $('#modal-paste').dataset.kind;
  const label = $('#paste-label').value.trim() || 'pasted';
  const cookie = $('#paste-cookie').value.trim();
  if (!cookie) { toast('Cookie 不能为空', true); submitPaste.pending = false; button.disabled = false; button.classList.remove('is-busy'); return; }
  try {
    if (kind === 'pool') {
      const r = await api('/api/pool', { body: { label, cookie } });
      toast(`号池新增 #${r.id}`);
    } else {
      const r = await api('/api/learners', {
        body: { label, platform: $('#paste-platform').value, source_cookie: cookie },
      });
      toast(`学习者新增 #${r.id}`);
    }
    closeModal();
    await refreshAfterAction();
  } catch (e) { toast(String(e.message), true); }
  finally { submitPaste.pending = false; button.disabled = false; button.classList.remove('is-busy'); }
}

function openTask(kind, learnerId, courseId) {
  return prepareModal(() => Promise.all([api(LEARNERS_PATH), api(COURSES_PATH), loadMetadata('/api/kinds')]),
    ([learners, courses, kinds]) => renderTaskModal(learners, courses, kinds, kind, learnerId, courseId));
}

function renderTaskModal(learners, courses, kinds, kind, learnerId, courseId) {
  if (!learners.length) return toast('先添加一个学习者', true);
  if (learnerId !== undefined && !learners.some((l) => l.id === learnerId)) {
    return toast('学习者已不存在', true);
  }
  if (courseId !== undefined && !courses.some((c) => c.id === courseId && c.learner_id === learnerId && !c.closed && !c.hidden)) {
    return toast('这门课当前不可选，请确认课程状态', true);
  }
  closeModal();
  modalData = { courses, kinds };
  $('#task-learner').innerHTML = learners.slice().sort((a, b) => b.id - a.id).map((l) =>
    `<option value="${l.id}">${esc(l.label)} · ${esc(l.platform)} · ${l.course_count || 0} 门课</option>`).join('');
  $('#task-kind').innerHTML = kinds.map((k) =>
    `<option value="${esc(k.kind)}">${esc(k.label)}${k.ready ? '' : '（未接入）'}</option>`).join('');
  $('#task-dotest').checked = false;
  $('#task-quizprobe').checked = false;
  clearScanLog();
  if (kind) $('#task-kind').value = kind;
  if (learnerId !== undefined) $('#task-learner').value = String(learnerId);
  taskLearnerChanged();
  if (courseId !== undefined) $('#task-course').value = String(courseId);
  showModal('#modal-task');
}

function taskLearnerChanged() {
  const lid = +$('#task-learner').value;
  const list = (modalData?.courses || []).filter(
    (c) => c.learner_id === lid && !c.closed && !c.hidden);
  const sel = $('#task-course');
  if (!list.length) {
    sel.innerHTML = '<option value="">（这个学习者还没扫到课程）</option>';
    $('#task-course-hint').innerHTML = '未扫描课程';
  } else {
    sel.innerHTML = list.map((c) => {
      const bits = [`${c.chapter_count || '?'} 节`];
      if (c.work_count >= 0) bits.push(`作业 ${c.work_count}`);
      if (c.exam_count >= 0) bits.push(`考试 ${c.exam_count}`);
      return `<option value="${c.id}">${esc(c.name)}${c.teacher ? ' · ' + esc(c.teacher) : ''} — ${bits.join(' / ')}</option>`;
    }).join('');
    $('#task-course-hint').innerHTML = `${list.length} 门课`;
  }
  taskKindChanged();
}

function taskKindChanged() {
  const k = $('#task-kind').value;
  const meta = modalData?.kinds.find((x) => x.kind === k) || {};
  const scanning = k === 'scan_quiz';
  $('#task-group-brush').style.display = k === 'brush' ? '' : 'none';
  // 扫题有自己的一组选项（试算 / 只扫某几节 / 节数上限），不要显示刷课那些
  const scanGroup = $('#task-group-scan');
  if (scanGroup) scanGroup.style.display = scanning ? '' : 'none';
  // 其它类型（作业/考试）才显示「暂未接入」提示；扫题是能用的
  const todoGroup = $('#task-group-todo');
  if (todoGroup) todoGroup.style.display = (k === 'brush' || scanning) ? 'none' : '';
  if (k !== 'brush' && !scanning) $('#task-todo-hint').textContent = meta.hint || '暂未接入';
}

/* ------------------------------------------------ 深扫 + 日志小窗（新建任务里用） */
let scanJob = null, scanTimer = null, scanRequest = 0;

function clearScanLog() {
  ++scanRequest;
  clearTimeout(scanTimer);
  scanTimer = null;
  scanJob = null;
  const el = $('#scan-log');
  if (el) el.textContent = '';
}

async function deepScanCurrent() {
  const cid = +$('#task-course').value;
  if (!cid) return toast('先选一门课', true);
  clearScanLog();
  const request = scanRequest;
  const el = $('#scan-log');
  el.textContent = '启动中…';
  try {
    const r = await api(`/api/courses/${cid}/scan_async`, { method: 'POST' });
    if (request !== scanRequest) return;
    scanJob = r.job;
    el.textContent = `${r.title}\n启动中…`;
    scanTimer = setTimeout(pollScanJob, 1200);
  } catch (e) {
    if (request !== scanRequest) return;
    el.textContent = `启动失败：${e.message}`;
    toast(String(e.message), true);
  }
}

async function pollScanJob() {
  if (!scanJob) return;
  const request = scanRequest;
  let st;
  try {
    st = await api(`/api/scan/${scanJob}`);
  } catch (e) {
    if (request !== scanRequest) return;
    $('#scan-log').textContent = `获取扫描进度失败：${e.message}`;
    toast(`获取扫描进度失败：${e.message}`, true);
    return;
  }
  if (request !== scanRequest) return;
  const lines = (st.lines || []).map((l) => `[${new Date(l.ts * 1000).toLocaleTimeString()}] ${l.text}`);
  const el = $('#scan-log');
  el.textContent = lines.join('\n') || '…';
  el.scrollTop = el.scrollHeight;
  if (st.state === 'running') {
    scanTimer = setTimeout(pollScanJob, 1200);
  } else {
    scanTimer = null;
    const r = st.result || {};
    el.textContent += `\n— ${st.state === 'done' ? '扫描完成' : '扫描失败'} —`;
    el.scrollTop = el.scrollHeight;
    if (st.state === 'done') {
      toast(`深扫完成：节 ${r.chapter_count ?? '?'} / 作业 ${r.work_count ?? '?'} / 考试 ${r.exam_count ?? '?'}`);
      await refreshAfterAction();
    } else {
      toast(`深扫失败：${r.error || '未知原因'}`, true);
    }
  }
}

async function submitTask() {
  if (submitTask.pending) return;
  submitTask.pending = true;
  const submitButton = $('#modal-task .actions .primary'); submitButton.disabled = true; submitButton.classList.add('is-busy');
  try {
  const kind = $('#task-kind').value;
  const meta = modalData?.kinds.find((x) => x.kind === kind) || {};
  // 作业 / 考试目前只在类型里占位，链路还没验收，后端也会 400，这里先挡一道。
  if (meta.ready === false) return toast(`${meta.label || kind} 暂未接入，先只做刷课`, true);
  const payload = {};
  if (kind === 'brush') {
    const cid = +$('#task-course').value;
    if (!cid) return toast('先选一门课（没课程就去学习者页扫描）', true);
    payload.course_id = cid;
    payload.rate = parseFloat($('#task-rate').value) || 1;
    // 试交依赖章节测验。
    if ($('#task-quizprobe').checked) $('#task-dotest').checked = true;
    payload.do_chapter_test = $('#task-dotest').checked;
    if ($('#task-quizprobe').checked) payload.quiz_probe_first = true;
  } else if (kind === 'scan_quiz') {
    const cid = +$('#task-course').value;
    if (!cid) return toast('先选一门课（没课程就去学习者页扫描）', true);
    payload.course_id = cid;
    // 「只扫这几节」按逗号/空格/顿号拆开，交给后端做标题前缀匹配
    const only = ($('#task-scan-only').value || '')
      .split(/[,，、\s]+/).map((x) => x.trim()).filter(Boolean);
    if (only.length) payload.only_chapters = only;
    const lim = parseInt($('#task-scan-limit').value, 10);
    if (lim > 0) payload.limit = lim;
    if ($('#task-scan-dry').checked) payload.dry_run = true;
  }
  try {
    const r = await api('/api/tasks', {
      body: { learner_id: +$('#task-learner').value, kind, payload },
    });
    toast(`任务 #${r.id} 已入队（队列第 ${r.queue_pos || 1} 位）— 刷完自动接着下一门`);
    await refreshAfterAction();
  } catch (e) { toast(String(e.message), true); }
  } finally { submitTask.pending = false; submitButton.disabled = false; submitButton.classList.remove('is-busy'); }
}

// 「打开浏览器」暂停使用：虚拟屏幕（Xvfb/x11vnc/noVNC）已经拆掉，
// 后端接口直接回 503，前端按钮是灰的，点了也不发请求。
function openBrowse() {
  toast('远程浏览器暂停使用', true);
}

/* 扫课程：按钮自己变成「正在扫描中」并且变灰，扫完自己变回来。
   中间不弹任何提示（以前一按就跳一堆提示，看着乱）。 */
function scanSummary(r) {
  return r.count + ' 门课，未结课中三项已核实 ' + r.verified + '/' + r.requested + ' 门';
}
let localScan = null, serverScanning = false, scanCheck = 0;
function paintScanButtons() {
  for (const button of document.querySelectorAll('button[data-scan-id]')) {
    button.disabled = localScan !== null || serverScanning;
    button.classList.toggle('is-busy', button.dataset.scanId === localScan);
    button.innerHTML = !button.disabled ? `${ic('scan')}扫描课程` :
      button.dataset.scanId === localScan ? '正在扫描中' : `${ic('scan')}扫描占用中`;
  }
}
async function syncScanStatus() {
  if (localScan !== null) return;
  const check = ++scanCheck;
  try {
    const status = await api('/api/scan-status');
    if (check !== scanCheck) return;
    serverScanning = status.busy;
    paintScanButtons();
  } catch { /* 保留上次状态，下一轮刷新重试 */ }
}
async function scanLearner(id, btn) {
  if (localScan !== null || serverScanning) return;
  ++scanCheck;
  localScan = String(id);
  paintScanButtons();
  toastBusy('正在扫描课程，通常要几十秒到几分钟…');
  try {
    const r = await api(`/api/learners/${id}/scan`, { body: { deep: -1 }, timeoutMs: 1800000 });
    toast(scanSummary(r));
  } catch (e) {
    serverScanning = true;
    toast('请求中断或扫描忙，正在核实后台状态：' + e.message, true);
  } finally {
    localScan = null;
    await syncScanStatus();
    paintScanButtons();
  }
  await refreshAfterAction();
}

/* 刷新任务点进度：只读每门课页面顶部的「已完成任务点: X/Y」，不深扫。
   42 门课约 3~6 分钟（每门只等目录 frame 出现，不读章节、不点作业）。
   平台没显示任务点就是没有 —— 读到 0/0 会显示成「无任务点」。 */
async function refreshJobProgress(id) {
  toastBusy('正在读取各课程的任务点进度，约 3~6 分钟…');
  try {
    const r = await api(`/api/learners/${id}/job-progress`, { method: 'POST', timeoutMs: 900000 });
    toast(`刷新完成：${r.scanned}/${r.total} 门读到平台统计`);
  } catch (e) { toast(String(e.message), true); }
  await refreshAfterAction();
}

async function scanAllLearners() {
  let learners;
  try { learners = await api(LEARNERS_PATH); }
  catch (e) { return toast(`加载学习者失败：${e.message}`, true); }
  if (!learners.length) return toast('还没有学习者', true);
  for (const l of learners) {
    try {
      const r = await api(`/api/learners/${l.id}/scan`, { body: { deep: -1 }, timeoutMs: 1800000 });
      toast(l.label + ': ' + scanSummary(r));
    } catch (e) { toast(`${l.label}: ${e.message}`, true); }
  }
  await refreshAfterAction();
}

async function scanCourse(id) {
  toastBusy('正在深扫这门课…');
  try {
    const r = await api(`/api/courses/${id}/scan`, { method: 'POST', timeoutMs: 300000 });
    toast(`节 ${r.chapter_count} / 作业 ${r.work_count} / 考试 ${r.exam_count}`);
  } catch (e) { toast(String(e.message), true); }
  await refreshAfterAction();
}

/* ---------------------------------------------------------------- 设置 */
function renderSettings(c) {
  const row = (label, sub, body) =>
    `<div class="frow"><div class="fl">${label}${sub ? `<small>${sub}</small>` : ''}</div><div class="fv">${body}</div></div>`;
  $('#settings').innerHTML = `
    ${row('槽位数', '同时跑几个浏览器', `<div class="inline"><input id="cfg-slots" class="w-slots" type="number" min="1" max="8" value="${esc(c.slots)}" inputmode="numeric">
        <span class="hint">1–8，改完需重启服务</span></div>`)}
    ${row('浏览器', '任务槽位的显示方式', `<select id="cfg-headless" style="max-width:220px">
          <option value="true" ${c.headless ? 'selected' : ''}>无窗口（后台运行）</option>
          <option value="false" ${!c.headless ? 'selected' : ''}>可见窗口</option>
        </select>`)}
    ${row('访问口令', '', `<div class="inline">
        <input id="cfg-token" class="w-token" type="text" placeholder="${c.has_token ? '已设置（留空不改）' : '未设置：只允许本机访问'}" autocomplete="off">
        <button class="danger" onclick="$('#cfg-token').value='';saveSettings(true)">清除口令</button></div>
        <div class="hint">设了之后所有 /api 都要带这个口令；清空需点「清除口令」</div>`)}
    ${row('监听地址', '只读', `<div class="ro">${esc(c.host)}:${esc(c.port)}</div>`)}
    ${row('时区 / 语言', '只读', `<div class="ro">${esc(c.timezone)} / ${esc(c.locale)}</div>`)}
    ${row('扩展目录', '只读', `<div class="ro" title="${esc(c.extension_dir)}">${esc(c.extension_dir)}</div>`)}
    ${row('启动参数', '只读', `<div class="ro wrap" title="${esc((c.chromium_args || []).join(' '))}">${esc((c.chromium_args || []).join(' '))}</div>`)}
    <div class="form-foot"><button class="primary" onclick="saveSettings()">保存设置</button></div>`;
}

async function saveSettings(forceToken) {
  if (saveSettings.pending) return;
  saveSettings.pending = true;
  const button = $('#settings .primary'); if (button) { button.disabled = true; button.classList.add('is-busy'); }
  try {
    const slotsText = $('#cfg-slots').value.trim();
    const slots = Number(slotsText);
    if (!Number.isInteger(slots) || slots < 1 || slots > 8) { toast('槽位数需为 1–8 的整数', true); return; }
    const body = { slots, headless: $('#cfg-headless').value === 'true' };
    // token：输入框留空 = 不改（用"清除"按钮才会送空串把口令删掉）。
    const tok = $('#cfg-token') ? $('#cfg-token').value.trim() : '';
    if (forceToken === true) body.token = '';
    else if (tok) body.token = tok;
    const r = await api('/api/config', { body });
    if (Object.prototype.hasOwnProperty.call(body, 'token')) {
      // 保存接口成功后更新客户端令牌；空串表示清除。
      TOKEN = body.token;
      try {
        if (TOKEN) localStorage.setItem(TOKEN_KEY, TOKEN);
        else localStorage.removeItem(TOKEN_KEY);
      } catch (e) { /* 隐私模式忽略 */ }
    }
    toast(r.note || '已保存');
    if (currentTab === 'settings') await refresh();
  } catch (e) { toast(String(e.message), true); }
  finally { saveSettings.pending = false; if (button) { button.disabled = false; button.classList.remove('is-busy'); } }
}

/* ---------------------------------------------------------------- 启动 */
// 点弹窗外的暗色遮罩关掉弹窗
$$('.modal').forEach((m) => {
  m.addEventListener('mousedown', (e) => { if (e.target === m) closeModal(); });
});

// toggle 事件不冒泡，用捕获阶段监听才能收到；用户一收起/展开就记下来
['#course-groups', '#task-groups'].forEach((sel) => {
  const el = $(sel);
  if (el) {
    el.addEventListener('toggle', (e) => {
      const d = e.target;
      if (d.tagName === 'DETAILS' && d.dataset.key) openState.set(d.dataset.key, d.open);
    }, true);
  }
});

function nextPollMs() {
  if (document.hidden) return 60000;
  const t = cache.stats?.tasks || {};
  return (t.running || 0) + (t.queued || 0) > 0 ? 3000 : 15000;
}

document.addEventListener('visibilitychange', () => {
  if (currentTab === 'settings') return;
  if (!document.hidden) refresh({ poll: true });
  else if (!refreshController) schedulePoll();
});

// 恢复上次的课程筛选开关（学习者在第一次渲染课程时恢复）
(function restoreCourseUi() {
  const ui = loadCourseUi();
  if ($('#show-closed')) $('#show-closed').checked = !!ui.closed;
  if ($('#show-hidden')) $('#show-hidden').checked = !!ui.hidden;
})();
logModeReady();
refresh();
