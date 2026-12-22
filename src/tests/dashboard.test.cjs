const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

const source = readFileSync(join(__dirname, '../brushctl/web/app.js'), 'utf8');
const coursesPath = '/api/courses?include_closed=1&include_hidden=1';
const eventsPath = '/api/events?limit=120';
const data = {
  '/api/stats': { tasks: {}, pool: {} }, '/api/slots': { n: 1 }, '/api/progress': [],
  [eventsPath]: [], '/api/pool': {}, '/api/learners': [{ id: 1, label: 'Learner' }],
  [coursesPath]: [{ id: 2, learner_id: 1, name: 'Course' }],
  '/api/tasks?limit=60': [], '/api/kinds': [{ kind: 'brush', ready: true }],
  '/api/login/platforms': { chaoxing: { name: 'Platform' } }, '/api/config': {},
  '/api/profiles': { items: [], total_bytes: 0, cache_bytes: 0 },
};
const response = (value, status = 200) => ({ status, ok: status === 200, text: async () => JSON.stringify(value) });
const settle = () => new Promise((resolve) => setImmediate(resolve));
test('task status hides stale results and reports video tail position', () => {
  const h = harness();
  const cell = (state, p) => h.run(`progressCell(${JSON.stringify({state, progress: JSON.stringify(p)})})`);
  const old = {result: null, finished_at: 1797440136.4682002};
  assert.match(cell('queued', old), /等待执行/);
  assert.match(cell('running', old), /正在准备/);
  assert.match(cell('failed', old), /执行失败 · 2026/);
  for (const state of ['queued', 'failed', 'running', 'done', 'cancelled']) {
    assert.doesNotMatch(cell(state, old), /result=|finished_at|1797440136/);
  }
  assert.match(cell('running', {stage:'补尾中', t:506, dur:719, percent:0}), /补尾中 · 8:26 \/ 11:59 · 剩余 3:33/);
});
function harness(handler = () => {}) {
  const elements = new Map(), requests = [], timers = new Map(), listeners = new Map();
  let timerId = 0;
  function el(key) {
    if (!elements.has(key)) {
      const classes = new Set();
      const attrs = new Map();
      elements.set(key, {
        style: {}, dataset: {}, addEventListener() {}, value: '', disabled: false, scrollTop: 0, clientHeight: 100, scrollHeight: 100, checked: false,
        classList: { add: (k) => classes.add(k), remove: (k) => classes.delete(k), contains: (k) => classes.has(k) },
        setAttribute: (k, v) => attrs.set(k, String(v)), getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
      });
    }
    return elements.get(key);
  }
  const document = {
    hidden: false, querySelector: el,
    querySelectorAll: (sel) => sel === '.modal' ? ['#modal-task', '#modal-login', '#modal-paste'].map(el) : sel === '.tab' || sel === '.panel' ? [] : [],
    addEventListener: (event, fn) => listeners.set(event, fn),
  };
  const context = {
    AbortController, URLSearchParams, document, location: { search: '?token=fixture' },
    confirm: () => true,
    DOMException,
    history: { replaceState() {} }, localStorage: { getItem() {}, setItem() {} },
    setTimeout: (fn, ms) => { timers.set(++timerId, { fn, ms }); return timerId; },
    clearTimeout: (id) => timers.delete(id), clearInterval: (id) => timers.delete(id),
    fetch: (path, opt) => {
      requests.push({ path, ...opt });
      return handler(path, opt) ?? Promise.resolve(response(data[path] ?? []));
    },
  };
  const run = (code) => runInNewContext(code, context);
  run(source);
  return { document, el, listeners, requests, run, timers, paths: () => requests.splice(0).map((r) => r.path) };
}

test('请求随标签页变化，设置不轮询，回前台立即刷新', async () => {
  const h = harness();
  await settle();
  assert.deepEqual(h.paths(), ['/api/stats', '/api/slots', '/api/progress', '/api/profiles']);
  for (const [tab, paths] of [
    ['pool', ['/api/stats', '/api/pool']],
    ['learners', ['/api/stats', '/api/learners', coursesPath]],
    ['tasks', ['/api/stats', '/api/tasks?limit=60']],
    ['logs', ['/api/stats', eventsPath]],
    ['settings', ['/api/config']],
  ]) {
    await h.run(`selectTab('${tab}')`);
    assert.deepEqual(h.paths(), paths);
  }
  assert.equal(h.timers.size, 0);
  await h.run("selectTab('tasks')");
  h.paths();
  h.document.hidden = true;
  h.listeners.get('visibilitychange')();
  assert.deepEqual([...h.timers.values()].map((t) => t.ms), []);
  h.document.hidden = false;
  h.listeners.get('visibilitychange')();
  await settle();
  assert.deepEqual(h.paths(), ['/api/stats', '/api/tasks?limit=60']);
  assert.deepEqual([...h.timers.values()].map((t) => t.ms), [15000]);
});

test('切页和连续刷新丢弃旧响应，只有当前刷新重排轮询', async () => {
  const pending = [];
  const h = harness((path) => path.startsWith('/api/tasks?')
    ? new Promise((resolve) => pending.push(resolve)) : undefined);
  const old = h.run("selectTab('tasks')");
  const newer = h.run('refresh()');
  pending[1](response([{ id: 2, learner_id: 1, course_name: 'New result' }]));
  await newer;
  pending[0](response([{ id: 1, learner_id: 1, course_name: 'Old result' }]));
  await old;
  assert.match(h.el('#task-groups').innerHTML, /New result/);
  const late = h.run('refresh()');
  await h.run("selectTab('settings')");
  pending[2](response([{ id: 3, course_name: 'Late result' }]));
  await late;
  assert.match(h.el('#task-groups').innerHTML, /New result/);
  assert.equal(h.timers.size, 0);
  assert.ok(h.requests.filter((r) => r.path.startsWith('/api/tasks?'))[0].signal.aborted);
  assert.ok(h.requests.every((r) => r.headers['X-Brush-Token'] === 'fixture'));
});

test('任务事件筛选跨轮询保留，切回日志标签恢复全局日志', async () => {
  const h = harness((path) => path === '/api/tasks/8/events?limit=120'
    ? Promise.resolve(response([{ message: 'Task only' }])) : undefined);
  await h.run('showEvents(8)');
  assert.match(h.el('#logbox').innerHTML, /Task only/);
  await h.run('refresh({ poll: true })');
  assert.match(h.el('#logbox').innerHTML, /Task only/);
  await h.run("selectTab('logs')");
  assert.match(h.el('#logbox').innerHTML, /暂无日志/);
});

test('弹窗独立取数、复用元数据，并忽略切页前打开的弹窗', async () => {
  let resolvePlatform;
  const h = harness((path) => path === '/api/login/platforms'
    ? new Promise((resolve) => { resolvePlatform = resolve; }) : undefined);
  await h.run("selectTab('learners')");
  h.paths();
  const late = h.run("openLogin('chaoxing')");
  await h.run("selectTab('tasks')");
  resolvePlatform(response(data['/api/login/platforms']));
  await late;
  assert.equal(h.el('#modal-login').classList.contains('open'), false);
  assert.deepEqual(h.paths(), ['/api/login/platforms', '/api/stats', '/api/tasks?limit=60']);
  await h.run("openPaste('learner')");
  assert.match(h.el('#paste-platform').innerHTML, /Platform/);
  assert.deepEqual(h.paths(), []);
  await h.run('quickBrush(2, 1)');
  assert.match(h.el('#task-learner').innerHTML, /Learner/);
  assert.equal(h.el('#task-learner').value, '1');
  assert.equal(h.el('#task-course').value, '2');
  assert.deepEqual(h.paths(), ['/api/learners', coursesPath, '/api/kinds']);
});

test('局部失败保留成功结果，删除学习者 409 显示后端原因', async () => {
  const h = harness((path, opt) => {
    if (path === coursesPath) return Promise.resolve(response({ detail: '课程读取失败' }, 500));
    if (path === '/api/learners/1' && opt.method === 'DELETE') {
      return Promise.resolve(response({ detail: '该学习者存在任务历史' }, 409));
    }
  });
  await h.run("selectTab('learners')");
  assert.match(h.el('#learner-table').innerHTML, /Learner/);
  assert.equal(h.el('#live').className, 'dot stale');
  assert.match(h.el('#toast').textContent, /课程读取失败/);
  h.paths();
  await h.run('delLearner(1)');
  assert.match(h.el('#toast').textContent, /学习者未删除.*存在任务历史/);
  assert.match(h.el('#learner-table').innerHTML, /Learner/);
  assert.deepEqual(h.paths(), ['/api/learners/1', '/api/stats', '/api/learners', coursesPath]);
});


test('刷新超时/失败后仍安排下一轮轮询', async () => {
  const h = harness((path) => path === '/api/stats' ? Promise.reject(new Error('offline')) : undefined);
  await settle();
  assert.deepEqual([...h.timers.values()].map((t) => t.ms).sort((a, b) => a - b), [2600, 15000]);
  assert.match(h.el('#toast').textContent, /offline/);
});

test('配置校验失败时显示明确提示且不发请求', async () => {
  const h = harness();
  h.paths();
  await h.run('saveSettings()');
  assert.match(h.el('#toast').textContent, /整数/);
  assert.deepEqual(h.paths(), []);
});

test('422 detail 数组转为可读错误文本', async () => {
  const h = harness((path) => path === '/api/learners/1/scan'
    ? Promise.resolve(response({ detail: [{ msg: 'field required' }, { msg: 'invalid value' }] }, 422)) : undefined);
  await h.run('scanLearner(1)');
  assert.match(h.el('#toast').textContent, /field required.*invalid value/);
});

test('课程和任务渲染分支可重复调用并保留滚动状态', async () => {
  const h = harness();
  await h.run("selectTab('learners')");
  await h.run('cache.courses = [{ id: 2, learner_id: 1, name: "Course", chapter_count: 1, work_count: 0, exam_count: 0, scanned_at: 1 }]; coursesSig = ""; renderCourses()');
  assert.match(h.el('#course-groups').innerHTML, /Course/);
  await h.run("selectTab('tasks')");
  h.el('#task-groups').scrollTop = 12;
  h.run('cache.tasks = [{ id: 1, learner_id: 1, learner_label: "Learner", course_name: "Course", state: "queued", progress: "" }]; renderTasks()');
  assert.match(h.el('#task-groups').innerHTML, /Course/);
  assert.equal(h.el('#task-groups').scrollTop, 12);
  const prior = h.el('#task-groups').innerHTML;
  h.run('renderTasks()');
  assert.equal(h.el('#task-groups').innerHTML, prior);
});


test('任务提交连续触发只发送一次 POST', async () => {
  let resolvePost;
  const h = harness((path, opt) => path === '/api/tasks' && opt.method === 'POST'
    ? new Promise((resolve) => { resolvePost = resolve; }) : undefined);
  h.run("modalData = { kinds: [{ kind: 'brush', ready: true }] }; $('#task-kind').value='brush'; $('#task-course').value='2'; $('#task-learner').value='1';");
  const first = h.run('submitTask()');
  const second = h.run('submitTask()');
  await settle();
  assert.equal(h.requests.filter((r) => r.path === '/api/tasks' && r.method === 'POST').length, 1);
  resolvePost(response({ id: 7, queue_pos: 1 }));
  await Promise.all([first, second]);
  assert.equal(h.el('#modal-task .actions .primary').disabled, false);
});


test('概览渲染浏览器档案，使用中的档案不给清理按钮', async () => {
  const h = harness();
  await settle();
  h.run(`cache.profiles = { total_bytes: 2200, cache_bytes: 2000, items: [
    { name: 'slot0', kind: 'profile', bytes: 2100, cache_bytes: 2000, files: 5, mtime: 1700000000, in_use: '槽位正在开浏览器' },
    { name: 'chaoxing-acc', kind: 'login', bytes: 100, cache_bytes: 0, files: 2, mtime: 1700000000, in_use: '' }]};
    renderProfiles()`);
  assert.ok(!h.el('#profiles-table').innerHTML, '折叠时不该渲染表格');
  assert.match(h.el('#profiles-hint').textContent, /2 个/);
  h.run(`toggleProfiles(true)`);
  assert.equal(h.el('#profiles-body').hidden, false);
  assert.equal(h.el('#profiles-toggle').textContent, '折叠');
  const html = h.el('#profiles-table').innerHTML;
  assert.match(html, /slot0/);
  assert.match(html, /登录窗口/);
  assert.match(html, /使用中/);
  assert.match(html, /2\.1 KB/);
  const rows = html.split('<tr>');
  assert.match(rows.find((r) => r.includes('slot0')), /disabled/);
  assert.doesNotMatch(rows.find((r) => r.includes('chaoxing-acc')), /disabled/);
  h.run(`toggleProfiles()`);
  assert.equal(h.el('#profiles-body').hidden, true);
  assert.equal(h.el('#profiles-toggle').textContent, '展开');
});

test('一键清理缓存只把空闲且有缓存的档案发给后端', async () => {
  const h = harness((path) => path === '/api/profiles/clean'
    ? Promise.resolve(response({ mode: 'cache', freed: 4096, ok: ['p1', 'p2'], failed: [] })) : undefined);
  h.run(`cache.profiles = { items: [
    { name: 'slot0', bytes: 10, cache_bytes: 10, in_use: '槽位正在开浏览器' },
    { name: 'p1', bytes: 20, cache_bytes: 20, in_use: '' },
    { name: 'p2', bytes: 30, cache_bytes: 5, in_use: '' },
    { name: 'p3', bytes: 40, cache_bytes: 0, in_use: '' }]};
    cleanAllCache()`);
  await settle();
  const post = h.requests.find((r) => r.path === '/api/profiles/clean');
  assert.ok(post, '没有发清理请求');
  const body = JSON.parse(post.body);
  assert.equal(body.mode, 'cache');
  assert.deepEqual(body.names, ['p1', 'p2']);
  assert.match(h.el('#toast').textContent, /4\.0 KB/);
});

test('清缓存按档案发请求，占用中的档案不会进名单', async () => {
  const h = harness((path) => path === '/api/profiles/clean'
    ? Promise.resolve(response({ mode: 'cache', freed: 2048, ok: ['probe-1'], failed: [] })) : undefined);
  h.run(`cache.profiles = { items: [
    { name: 'slot0', bytes: 10, cache_bytes: 10, in_use: '槽位正在开浏览器' },
    { name: 'probe-1', bytes: 20, cache_bytes: 20, in_use: '' },
    { name: 'probe-2', bytes: 30, cache_bytes: 0, in_use: '' }]};
    cleanProfiles('cache')`);
  await settle();
  const post = h.requests.find((r) => r.path === '/api/profiles/clean');
  assert.ok(post, '没有发清理请求');
  const body = JSON.parse(post.body);
  assert.equal(body.mode, 'cache');
  assert.deepEqual(body.names, ['slot0', 'probe-1'].slice(1));
  assert.match(h.el('#toast').textContent, /释放 2\.0 KB/);
});

test('题库工具取数、渲染并支持删除条目', async () => {
  const h = harness((path) => {
    if (path.startsWith('/api/bank?')) {
      return Promise.resolve(response({
        total: 1, count: 188, limit: 30, offset: 0,
        items: [{ key: 'k1', q: '货币政策的中介目标', answer: '利率', qtype: 0,
          kind: '单选', src: 'task40:1', options: [{ letter: 'A', text: '利率' }], bare: false }],
      }));
    }
    if (path === '/api/bank/delete') return Promise.resolve(response({ deleted: 1, count: 187 }));
    return undefined;
  });
  await h.run('openBank()');
  await settle();
  assert.ok(h.paths().some((p) => p.startsWith('/api/bank?')));
  assert.match(h.el('#bank-table').innerHTML, /货币政策的中介目标/);
  assert.match(h.el('#bank-table').innerHTML, /利率/);
  assert.match(h.el('#bank-page').textContent, /第 1-1 条 \/ 1/);
  h.run("delBank({ dataset: { key: 'k1' } })");
  await settle();
  const post = h.requests.find((r) => r.path === '/api/bank/delete');
  assert.equal(JSON.parse(post.body).keys[0], 'k1');
  assert.match(h.el('#toast').textContent, /已删 1 条/);
});

test('题库搜索带关键词与裸答案过滤', async () => {
  const h = harness((path) => path.startsWith('/api/bank?')
    ? Promise.resolve(response({ total: 0, count: 188, limit: 30, offset: 0, items: [] })) : undefined);
  h.run("$('#bank-q').value = '货币政策'; $('#bank-bareonly').checked = true; bankSearch()");
  await settle();
  const path = h.paths().find((p) => p.startsWith('/api/bank?'));
  assert.match(path, /q=%E8%B4%A7%E5%B8%81%E6%94%BF%E7%AD%96/);
  assert.match(path, /bare_only=true/);
  assert.match(h.el('#bank-table').innerHTML, /没有裸答案条目/);
});

/* ------------------------------------------------------- 日志面板（2026-12-04） */

/* `/api/events` 是 ORDER BY id DESC，最新的在最前 —— 测试数据必须同序，
   否则「同一节只留最新一条心跳」这件事测不出来。 */
const logRows = [
  { id: 4, ts: 1796321030, level: 'progress', slot: 0,
    data: JSON.stringify({ chapter: '11.1 生命是什么 2', stage: '播放中', t: 456, dur: 912, percent: 50 }) },
  { id: 3, ts: 1796321020, level: 'progress', slot: 0,
    data: JSON.stringify({ chapter: '11.1 生命是什么 2', stage: '播放中', t: 272, dur: 912, percent: 30 }) },
  { id: 2, ts: 1796321010, level: 'debug', slot: 0, message: 'AI 逐题 1 条（Q1 单选 → C）' },
  { id: 1, ts: 1796321000, level: 'info', slot: 0, message: '第一节：整节任务点已完成 ✓' },
];

test('日志首次渲染停在最上面，不自动贴底', () => {
  const h = harness();
  h.el('#logbox').scrollHeight = 4000;   // 有内容可滚
  h.el('#logbox').clientHeight = 500;
  h.run('renderLogRows("#logbox", [])');  // 置位 pinned 之前先跑一遍空数据
  const box = h.el('#logbox');
  box.dataset.pinned = '';                // 模拟「刚切到日志页」
  box.scrollTop = 1200;                   // 假装上次滚到了中间
  h.run(`renderLogRows('#logbox', ${JSON.stringify(logRows)})`);
  assert.equal(box.scrollTop, 0, '首次渲染必须回到最上面');
  assert.equal(box.dataset.pinned, '1');
});

test('resetLogScroll 清掉 pinned 并把位置归零', () => {
  const h = harness();
  const box = h.el('#logbox');
  box.dataset.pinned = '1';
  box.scrollTop = 900;
  h.run('resetLogScroll()');
  assert.equal(box.scrollTop, 0);
  assert.equal(box.dataset.pinned, '');
});

test('简洁模式保留播放中心跳摘要、压掉逐题', () => {
  const h = harness();
  h.run(`setLogMode('brief'); renderLogRows('#logbox', ${JSON.stringify(logRows)})`);
  const html = h.el('#logbox').innerHTML;
  assert.match(html, /整节任务点已完成/, '普通事件要留');
  assert.doesNotMatch(html, /AI 逐题/, '逐题明细在简洁模式应压掉');
  // 同一节两条心跳只留最后一条，并且是可读的摘要而不是裸 JSON
  assert.equal((html.match(/生命是什么/g) || []).length, 1, '同一节只留一条心跳');
  assert.match(html, /播放中/);
  assert.match(html, /7:36\/15:12/);
  assert.match(html, /50%/);
  assert.doesNotMatch(html, /"percent"/, '不能把原始 JSON 当摘要显示');
});

test('详细模式保留逐题与数据明细', () => {
  const h = harness();
  h.run(`setLogMode('full'); renderLogRows('#logbox', ${JSON.stringify(logRows)})`);
  const html = h.el('#logbox').innerHTML;
  assert.match(html, /AI 逐题/);
  assert.match(html, /logdata/);
});

test('概览卡片不显示心跳', () => {
  const h = harness();
  h.run(`renderLogRows('#overview-log', ${JSON.stringify(logRows)}, { overview: true })`);
  const html = h.el('#overview-log').innerHTML;
  assert.doesNotMatch(html, /播放中/);
  assert.match(html, /整节任务点已完成/);
});

test('任务有未完成章节时显示已完成并标注失败/跳过章数', () => {
  const h = harness();
  const html = h.run(`progressCell(${JSON.stringify({
    state: 'done',
    progress: JSON.stringify({result: {
      course: '示例课程', rate: 1, total: 4, completed: 2, left: 1, unsupported: 1,
      chapters: [{chapter: '1', ok: true}, {chapter: '2', ok: true},
        {chapter: '3', ok: false}, {chapter: '4', ok: false, unsupported: ['vote']}],
    }}),
  })})`);
  assert.match(html, /完成 2\/4 节/);
  assert.match(html, /失败\/跳过 2 章/);
});

test('任务页有清除已完成按钮', () => {
  const html = readFileSync(join(__dirname, '../brushctl/web/index.html'), 'utf8');
  assert.match(html, /clearDoneTasks\(\)/);
  assert.match(html, /清除已完成/);
});

test('系统设置只显示可改项，不显示只读技术信息', () => {
  const h = harness();
  h.run(`renderSettings({slots: 2, headless: true, has_token: false, host: '0.0.0.0', port: 8787,
    timezone: 'Asia/Shanghai', locale: 'zh-CN', extension_dir: '/app/patches', chromium_args: ['--x']})`);
  const html = h.el('#settings').innerHTML;
  assert.match(html, /槽位数/);
  assert.match(html, /访问口令/);
  assert.doesNotMatch(html, /只读/);
  assert.doesNotMatch(html, /监听地址|时区 \/ 语言|扩展目录|启动参数/);
  assert.doesNotMatch(html, /清除口令/, '没有口令时不显示清除按钮');
});
