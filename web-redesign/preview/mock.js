/* 仅用于独立预览：用内存里的模拟数据替代后端 /api。
   正式部署的 index.html / app.js / style.css 里没有任何这里的内容。
   预览地址后面加 ?alert=1 可以看「额度用完」提示；?empty=1 看空数据状态。 */
(function () {
  const q = new URLSearchParams(location.search);
  const EMPTY = q.has('empty');
  const now = () => Math.floor(Date.now() / 1000);
  const T0 = now();
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } });
  const err = (status, detail) => json({ detail }, status);

  /* ---------------- 数据 ---------------- */
  let learners = EMPTY ? [] : [
    { id: 1, label: '张三（学习通）', platform: 'chaoxing', cookie_names: ['UID', '_d', 'vc3', 'xxtenc'], cookie_count: 14, created_at: T0 - 86400 * 20 },
    { id: 2, label: '李四', platform: 'chaoxing', cookie_names: ['UID', '_d', 'vc3'], cookie_count: 11, created_at: T0 - 86400 * 9 },
    { id: 3, label: '王五-智慧树', platform: 'zhihuishu', cookie_names: ['CASLOGC', 'SESSION'], cookie_count: 6, created_at: T0 - 86400 * 2 },
  ];
  const mk = (id, lid, name, o = {}) => ({
    id, learner_id: lid, name, teacher: o.teacher || '', chapter_count: o.ch ?? 24, work_count: o.w ?? 3, exam_count: o.e ?? 1,
    closed: o.closed ? 1 : 0, hidden: o.hidden ? 1 : 0, scanned_at: T0 - 3600 * 5,
    job_total: o.jt ?? 0, job_done: o.jd ?? 0, job_percent: o.jt ? Math.round((o.jd * 100) / o.jt) : 0, job_scanned: o.js ?? 1,
    detail: JSON.stringify(o.detail || { work: { checked: true, total: 3, done: 3, future: 0 }, exam: { checked: true, total: 1, done: 0, future: 0 } }),
  });
  let courses = EMPTY ? [] : [
    mk(101, 1, '大学英语（三）', { teacher: '陈老师', jt: 112, jd: 89 }),
    mk(102, 1, '马克思主义基本原理概论', { teacher: '刘老师', ch: 18, jt: 64, jd: 64 }),
    mk(103, 1, '高等数学 A（下）', { teacher: '赵老师', ch: 31, jt: 140, jd: 12, detail: { work: { checked: true, total: 8, done: 5, future: 2 }, exam: { checked: true, total: 1, done: 0, future: 1 } } }),
    mk(104, 1, '大学生心理健康教育', { teacher: '孙老师', ch: 12, jt: 36, jd: 0, detail: { work: { checked: true, total: 0, done: 0 }, exam: { checked: true, total: 0, done: 0 } } }),
    mk(105, 1, '中国近现代史纲要', { ch: 16, jt: 0, js: 1, detail: { work: { checked: false }, exam: { checked: false } } }),
    mk(106, 1, '军事理论', { ch: 10, jt: 30, jd: 30, closed: 1 }),
    mk(107, 1, '体育与健康（旧版课程，已被手动隐藏）', { jt: 20, jd: 4, hidden: 1 }),
    mk(108, 1, '计算机应用基础', { ch: 20, jt: 80, jd: 41, detail: { work: { checked: true, total: 4, done: 2, future: 0, stale: true }, exam: { checked: true, failed: true } } }),
    mk(201, 2, '线性代数', { teacher: '周老师', jt: 90, jd: 55 }),
    mk(202, 2, '概率论与数理统计', { teacher: '吴老师', jt: 100, jd: 100 }),
    mk(203, 2, '大学物理实验', { jt: 24, jd: 0 }),
    mk(301, 3, '数据结构与算法', { teacher: '郑老师', ch: 40, jt: 210, jd: 130 }),
    mk(302, 3, '操作系统原理', { teacher: '冯老师', jt: 150, jd: 20 }),
  ];
  let pool = EMPTY ? [] : [
    { id: 1, label: 'dx-main', uname: '138****2201', status: 'active', quota_spent_today: 0, energy: 5, daily_used: 14, cooldown_until: 0, ok_count: 312, fail_count: 4, last_used_at: T0 - 120 },
    { id: 2, label: 'dx-backup', uname: '159****8830', status: 'active', quota_spent_today: 0, energy: -1, daily_used: 9, cooldown_until: 0, ok_count: 188, fail_count: 1, last_used_at: T0 - 900 },
    { id: 3, label: 'dx-3', uname: '', status: 'cooling', quota_spent_today: 1, energy: 0, daily_used: 19, cooldown_until: T0 + 3600 * 6, ok_count: 241, fail_count: 7, last_used_at: T0 - 3600 },
    { id: 4, label: 'dx-4', uname: '186****0044', status: 'active', quota_spent_today: 0, energy: 3, daily_used: 0, cooldown_until: 0, ok_count: 12, fail_count: 0, last_used_at: 0 },
    { id: 5, label: 'dx-old', uname: '', status: 'dead', quota_spent_today: 0, energy: -1, daily_used: 0, cooldown_until: 0, ok_count: 55, fail_count: 30, last_used_at: T0 - 86400 * 4 },
  ];
  const prog = (o) => JSON.stringify(o);
  let tasks = EMPTY ? [] : [
    { id: 12, learner_id: 1, kind: 'brush', state: 'running', queue_pos: 1, course_id: 101, course_name: '大学英语（三）', last_error: '', progress: '' },
    { id: 13, learner_id: 1, kind: 'brush', state: 'queued', queue_pos: 2, course_id: 103, course_name: '高等数学 A（下）', last_error: '', progress: '' },
    { id: 14, learner_id: 1, kind: 'brush', state: 'queued', queue_pos: 3, course_id: 104, course_name: '大学生心理健康教育', last_error: '', progress: '' },
    { id: 11, learner_id: 1, kind: 'brush', state: 'done', queue_pos: 0, course_id: 102, course_name: '马克思主义基本原理概论', last_error: '', progress: prog({ result: { course: '马克思主义基本原理概论', rate: 1.5, chapters: Array.from({ length: 18 }, (_, i) => ({ chapter: `${i + 1}.1`, done: true })) } }) },
    { id: 10, learner_id: 2, kind: 'brush', state: 'failed', queue_pos: 0, course_id: 201, course_name: '线性代数', last_error: '章节 3.2 打开失败：页面未加载（超时）', progress: prog({ total: 20, percent: 15, index: 3, chapter: '3.2 矩阵的秩', stage: '打开章节' }) },
    { id: 9, learner_id: 2, kind: 'brush', state: 'queued', queue_pos: 1, course_id: 203, course_name: '大学物理实验', last_error: '', progress: '' },
    { id: 8, learner_id: 3, kind: 'brush', state: 'blocked', queue_pos: 1, course_id: 301, course_name: '数据结构与算法', last_error: '号池无可用账号', progress: '' },
    { id: 7, learner_id: 2, kind: 'scan_quiz', state: 'cancelled', queue_pos: 0, course_id: 202, course_name: '概率论与数理统计', last_error: '', progress: '' },
  ];
  let bank = Array.from({ length: 83 }, (_, i) => ({
    key: 'k' + i, q: ['货币政策的中介目标是', '下列哪项属于马克思主义哲学的基本问题', 'The word “inevitable” most nearly means', '矩阵 A 可逆的充要条件是'][i % 4] + (i > 3 ? `（变体 ${i}）` : ''),
    answer: i % 9 === 0 ? 'C' : ['利率', '思维和存在的关系问题', 'unavoidable', '|A| ≠ 0'][i % 4], qtype: 0, kind: ['单选', '多选', '判断'][i % 3], src: `task${40 + (i % 5)}:${i}`,
    options: [{ letter: 'A', text: '利率' }, { letter: 'B', text: '汇率' }, { letter: 'C', text: '货币供应量' }], bare: i % 9 === 0,
  }));
  let profiles = [
    { name: 'slot0', kind: 'profile', bytes: 612e6, cache_bytes: 540e6, files: 4210, mtime: T0 - 20, in_use: '槽位正在开浏览器' },
    { name: 'slot1', kind: 'profile', bytes: 388e6, cache_bytes: 301e6, files: 2988, mtime: T0 - 3600 * 3, in_use: '' },
    { name: 'chaoxing-张三', kind: 'login', bytes: 41e6, cache_bytes: 12e6, files: 410, mtime: T0 - 86400, in_use: '' },
    { name: 'browse-1', kind: 'profile', bytes: 154e6, cache_bytes: 120e6, files: 1100, mtime: T0 - 86400 * 2, in_use: '' },
    { name: 'probe-7f3a', kind: 'profile', bytes: 22e6, cache_bytes: 18e6, files: 140, mtime: T0 - 86400 * 6, in_use: '' },
  ];
  let config = { slots: 2, headless: true, extension_dir: '/app/patches/stj_ext_patched', host: '0.0.0.0', port: 8787, autostart: false, locale: 'zh-CN', timezone: 'Asia/Shanghai', has_token: true,
    chromium_args: ['--disable-gpu', '--no-sandbox', '--autoplay-policy=no-user-gesture-required', '--disable-features=Translate', '--load-extension=/app/patches/stj_ext_patched'] };
  let events = [];
  let evId = 0;
  const ev = (level, message, o = {}) => events.unshift({ id: ++evId, ts: now(), level, task_id: o.task ?? null, slot: o.slot ?? null, message, data: o.data ? JSON.stringify(o.data) : null });
  if (!EMPTY) {
    [['info', '任务 #12 开始：大学英语（三）', 12, 0], ['info', '第一节：整节任务点已完成 ✓', 12, 0], ['debug', 'AI 逐题 1 条（Q1 单选 → C）', 12, 0],
      ['info', '章节测验：题库命中 5/6，1 题走搜题酱', 12, 0], ['warn', '搜题酱返回 4002：号 dx-3 今日额度已用尽，换号', 12, 0],
      ['info', '2.1 Unit 2 Reading：开始播放，倍速 1.5x', 12, 0]].reverse().forEach(([l, m, t, s], i) => { ev(l, m, { task: t, slot: s }); events[0].ts = T0 - 400 + i * 40; });
    ev('error', '任务 #10 失败：章节 3.2 打开失败：页面未加载（超时）', { task: 10, slot: 1 }); events[0].ts = T0 - 900;
  }

  /* 让运行中的任务动起来 */
  let tick = 0;
  function advance() {
    const t = tasks.find((x) => x.state === 'running');
    if (!t) return;
    tick++;
    const per = 912, tt = (tick * 14) % per, idx = 2 + Math.floor((tick * 14) / per);
    t.progress = prog({ chapter: `2.${idx} Unit 2 Reading`, index: idx, total: 24, percent: Math.round((tt / per) * 100), stage: '播放中', t: tt, dur: per, rate: 1.5 });
    ev('progress', '', { task: t.id, slot: 0, data: { chapter: `2.${idx} Unit 2 Reading`, stage: '播放中', t: tt, dur: per, percent: Math.round((tt / per) * 100) } });
    events.length = Math.min(events.length, 300);
  }

  function progressList() {
    const out = [];
    for (const l of learners) {
      const ts = tasks.filter((t) => t.learner_id === l.id && t.kind === 'brush');
      if (!ts.length) continue;
      let done = 0, total = 0, cur = null, doneN = 0; const queue = [];
      for (const t of ts) {
        const c = courses.find((x) => x.id === t.course_id) || {}; const p = t.progress ? JSON.parse(t.progress) : {};
        if (t.state === 'done') { const n = (p.result?.chapters || []).length || c.chapter_count || 0; total += n; done += n; doneN++; }
        else if (t.state === 'running') { total += p.total || 0; done += Math.max(0, (p.index || 1) - 1); cur = { task_id: t.id, course: t.course_name, index: p.index || 0, total: p.total || 0, percent: p.percent || 0, chapter: p.chapter || '', stage: p.stage || '' }; }
        else if (t.state === 'queued' || t.state === 'blocked') { total += c.chapter_count || 0; queue.push({ task_id: t.id, course: t.course_name, state: t.state, pos: t.queue_pos }); }
      }
      out.push({ learner_id: l.id, label: l.label, platform: l.platform, courses: courses.filter((c) => c.learner_id === l.id && !c.closed && !c.hidden).length, done_tasks: doneN, queue, current: cur, chapters_done: done, chapters_total: total, percent: total ? Math.round((done / total) * 100) : 0 });
    }
    return out;
  }
  const stats = () => {
    const by = {}; tasks.forEach((t) => { by[t.state] = (by[t.state] || 0) + 1; });
    const st = {}; pool.forEach((a) => { st[a.status] = (st[a.status] || 0) + 1; });
    return { tasks: by, learners: learners.length, presets: ['chaoxing', 'zhihuishu', 'welearn'], handlers: ['brush', 'scan_quiz'], platforms: {},
      bank: { count: EMPTY ? 0 : 1842, bare: EMPTY ? 0 : bank.filter((b) => b.bare).length * 4 },
      pool: { by_status: st, used_today: pool.reduce((n, a) => n + a.daily_used, 0), inflight: tasks.some((t) => t.state === 'running') ? 1 : 0,
        quota_spent_today: pool.filter((a) => a.quota_spent_today).length, exhausted: q.has('alert'), resume_at: q.has('alert') ? T0 + 3600 * 5 : 0 } };
  };

  /* 模拟的远程浏览器画面 */
  let shot = 0;
  function screen() {
    const c = document.createElement('canvas'); c.width = 1200; c.height = 780; const g = c.getContext('2d');
    g.fillStyle = '#f4f6fa'; g.fillRect(0, 0, 1200, 780); g.fillStyle = '#2b5fa8'; g.fillRect(0, 0, 1200, 70);
    g.fillStyle = '#fff'; g.font = 'bold 30px sans-serif'; g.fillText('学习通 · 全部课程（预览画面）', 30, 46);
    for (let i = 0; i < 6; i++) { const x = 30 + (i % 3) * 385, y = 100 + Math.floor(i / 3) * 290; g.fillStyle = '#fff'; g.fillRect(x, y, 360, 260); g.fillStyle = ['#cfe0f7', '#d9efe3', '#f7e6c8'][i % 3]; g.fillRect(x, y, 360, 150); g.fillStyle = '#25324a'; g.font = '22px sans-serif'; g.fillText(courses[i % courses.length].name.slice(0, 14), x + 16, y + 190); g.fillStyle = '#7a869c'; g.font = '18px sans-serif'; g.fillText('点击这里会转发给后端', x + 16, y + 225); }
    g.fillStyle = '#c0504d'; g.font = '20px sans-serif'; g.fillText('刷新 #' + (++shot), 1060, 46);
    return c.toDataURL('image/jpeg', 0.7).split(',')[1];
  }
  const qrUrl = () => { const c = document.createElement('canvas'); c.width = c.height = 180; const g = c.getContext('2d'); g.fillStyle = '#fff'; g.fillRect(0, 0, 180, 180); g.fillStyle = '#1c2638'; let s = Date.now() % 997;
    for (let y = 0; y < 18; y++) for (let x = 0; x < 18; x++) { s = (s * 9301 + 49297) % 233280; if (s / 233280 > 0.5) g.fillRect(x * 10, y * 10, 10, 10); } return c.toDataURL(); };
  window.__mockQr = qrUrl;

  /* ---------------- 路由 ---------------- */
  let scanning = false, scanJobs = {}, logins = {};
  const nid = (arr) => Math.max(0, ...arr.map((x) => x.id)) + 1;
  async function route(path, method, body) {
    const url = new URL(path, location.origin); const p = url.pathname; const sp = url.searchParams; let m;
    await sleep(60 + Math.random() * 120);
    if (p === '/api/stats') return stats();
    if (p === '/api/slots') return { n: config.slots, headless: config.headless, recently_active: tasks.some((t) => t.state === 'running') ? [0] : [] };
    if (p === '/api/progress') { advance(); return progressList(); }
    if (p === '/api/profiles') return { items: profiles, total_bytes: profiles.reduce((n, x) => n + x.bytes, 0), cache_bytes: profiles.reduce((n, x) => n + x.cache_bytes, 0) };
    if (p === '/api/profiles/clean') {
      let freed = 0; await sleep(900);
      for (const n of body.names) { const it = profiles.find((x) => x.name === n); if (!it) continue; if (body.mode === 'all') { freed += it.bytes; profiles = profiles.filter((x) => x !== it); } else { freed += it.cache_bytes; it.bytes -= it.cache_bytes; it.cache_bytes = 0; } }
      return { mode: body.mode, freed, ok: body.names, failed: [] };
    }
    if (p === '/api/pool' && method === 'GET') return { stats: { used_today: stats().pool.used_today, inflight: stats().pool.inflight, quota_spent_today: stats().pool.quota_spent_today }, accounts: pool };
    if (p === '/api/pool' && method === 'POST') { const id = nid(pool); pool.push({ id, label: body.label, uname: '', status: 'active', quota_spent_today: 0, energy: -1, daily_used: 0, cooldown_until: 0, ok_count: 0, fail_count: 0, last_used_at: 0 }); return { id }; }
    if ((m = p.match(/^\/api\/pool\/(\d+)(\/\w[\w-]*)?$/))) {
      const a = pool.find((x) => x.id === +m[1]); if (!a) return err(404, '账号不存在');
      if (m[2] === '/probe') { await sleep(1200); a.last_used_at = now(); return { ok: a.status !== 'dead', message: a.status !== 'dead' ? `号 ${a.id} 存活` : `号 ${a.id} 异常（errNo=4001）` }; }
      if (m[2] === '/reset') { await sleep(500); a.status = 'active'; a.cooldown_until = 0; a.quota_spent_today = 0; return { ok: true, notice: '' }; }
      if (m[2] === '/browser-login') return { ok: true, notice: `已把「${a.label}」设为浏览器账号（重开窗口生效）` };
      if (method === 'PATCH') { a.label = body.label; return { ok: true }; }
      if (method === 'DELETE') { pool = pool.filter((x) => x !== a); return { ok: '1' }; }
    }
    if (p === '/api/learners' && method === 'GET') return learners.map((l) => { const cs = courses.filter((c) => c.learner_id === l.id && !c.closed && !c.hidden); return { ...l, course_count: cs.length, scanned_at: cs.length ? T0 - 3600 * 5 : 0 }; });
    if (p === '/api/learners' && method === 'POST') { const id = nid(learners); learners.push({ id, label: body.label, platform: body.platform, cookie_names: ['UID'], cookie_count: 3, created_at: now() }); return { id }; }
    if ((m = p.match(/^\/api\/learners\/(\d+)(\/[\w-]+)?$/))) {
      const l = learners.find((x) => x.id === +m[1]); if (!l) return err(404, '学习者不存在');
      if (m[2] === '/scan') { scanning = true; await sleep(3500); scanning = false; const n = courses.filter((c) => c.learner_id === l.id && !c.closed && !c.hidden).length; return { count: n, verified: n, requested: n }; }
      if (m[2] === '/browse') return { ok: true, sid: 'mock1' };
      if (m[2] === '/job-progress') return { scanned: 3, total: 4 };
      if (method === 'PATCH') { l.label = body.label; return { ok: true }; }
      if (method === 'DELETE') { if (tasks.some((t) => t.learner_id === l.id)) return err(409, '该学习者仍有任务记录，请先清理任务记录'); learners = learners.filter((x) => x !== l); courses = courses.filter((c) => c.learner_id !== l.id); return { ok: '1' }; }
    }
    if (p === '/api/scan-status') return { busy: scanning };
    if (p === '/api/courses') return courses.map((c) => ({ ...c, learner_label: (learners.find((l) => l.id === c.learner_id) || {}).label }));
    if ((m = p.match(/^\/api\/courses\/(\d+)\/hide$/))) { const c = courses.find((x) => x.id === +m[1]); if (c) c.hidden = +sp.get('hidden'); return { ok: true }; }
    if ((m = p.match(/^\/api\/courses\/(\d+)\/scan_async$/))) { const job = 'j' + Date.now(); scanJobs[job] = { t0: Date.now() }; return { job, title: '深扫：' + (courses.find((x) => x.id === +m[1]) || {}).name }; }
    if ((m = p.match(/^\/api\/scan\/(\w+)$/))) { const j = scanJobs[m[1]]; const s = (Date.now() - j.t0) / 1000; const lines = ['打开课程目录', '读取章节 24 节', '核对作业 3 项', '核对考试 1 项'].slice(0, Math.min(4, 1 + Math.floor(s / 1.2))).map((text, i) => ({ ts: now() - 4 + i, text }));
      return s > 5 ? { state: 'done', lines, result: { chapter_count: 24, work_count: 3, exam_count: 1 } } : { state: 'running', lines }; }
    if (p === '/api/kinds') return [{ kind: 'brush', label: '刷课', ready: true, hint: '' }, { kind: 'scan_quiz', label: '扫题入库', ready: true, hint: '' }, { kind: 'homework', label: '作业', ready: false, hint: '暂未接入' }, { kind: 'exam', label: '考试', ready: false, hint: '暂未接入' }];
    if (p === '/api/tasks' && method === 'GET') { advance(); return tasks.slice().sort((a, b) => b.id - a.id).map((t) => ({ ...t, learner_label: (learners.find((l) => l.id === t.learner_id) || {}).label })); }
    if (p === '/api/tasks' && method === 'POST') { const id = nid(tasks); const c = courses.find((x) => x.id === body.payload.course_id) || {}; const pos = Math.max(0, ...tasks.filter((t) => t.learner_id === body.learner_id && t.state === 'queued').map((t) => t.queue_pos)) + 1; tasks.push({ id, learner_id: body.learner_id, kind: body.kind, state: 'queued', queue_pos: pos, course_id: c.id, course_name: c.name || '', last_error: '', progress: '' }); return { id, queue_pos: pos }; }
    if ((m = p.match(/^\/api\/tasks\/(\d+)(\/\w+)?$/))) {
      const t = tasks.find((x) => x.id === +m[1]); if (!t) return err(404, '任务不存在');
      if (m[2] === '/events') return events.filter((e) => e.task_id === t.id).slice(0, +sp.get('limit') || 120);
      if (m[2] === '/cancel') { const was = t.state === 'running'; t.state = 'cancelled'; return { ok: true, stopped: was }; }
      if (m[2] === '/retry') { t.state = 'queued'; t.last_error = ''; t.queue_pos = 9; return { ok: true }; }
      if (m[2] === '/move') { const g = tasks.filter((x) => x.learner_id === t.learner_id && x.state === 'queued').sort((a, b) => a.queue_pos - b.queue_pos); const i = g.indexOf(t), j = sp.get('dir') === 'up' ? i - 1 : i + 1; if (g[j]) { [t.queue_pos, g[j].queue_pos] = [g[j].queue_pos, t.queue_pos]; } return { ok: true }; }
      if (method === 'DELETE') { tasks = tasks.filter((x) => x !== t); return { ok: '1' }; }
    }
    if (p === '/api/events') { advance(); return events.slice(0, +sp.get('limit') || 120); }
    if (p === '/api/bank' && method === 'GET') {
      let list = bank.slice(); const kw = (sp.get('q') || '').toLowerCase(); if (kw) list = list.filter((b) => (b.q + b.answer + b.src).toLowerCase().includes(kw)); if (sp.get('bare_only')) list = list.filter((b) => b.bare); if (sp.get('order') === 'old') list.reverse();
      const off = +sp.get('offset') || 0, lim = +sp.get('limit') || 30; return { total: list.length, count: list.length, limit: lim, offset: off, items: list.slice(off, off + lim) };
    }
    if (p === '/api/bank/delete') { bank = bank.filter((b) => !body.keys.includes(b.key)); return { deleted: body.keys.length, count: bank.length }; }
    if (p === '/api/bank/drop-bare') { const n = bank.filter((b) => b.bare).length; bank = bank.filter((b) => !b.bare); return { deleted: n }; }
    if (p === '/api/bank/import') { await sleep(600); return { added: 12, updated: 0, skipped: 3, bad_count: 0, count: bank.length + 12 }; }
    if (p === '/api/config' && method === 'GET') return config;
    if (p === '/api/config' && method === 'POST') { if (body.slots != null) config.slots = body.slots; if (body.headless != null) config.headless = body.headless; if (body.token != null) config.has_token = !!body.token; await sleep(300); return { ok: '1', note: '已写入 config.yaml；槽位数需重启服务生效', ...config }; }
    if (p === '/api/login/platforms') return { dx: { name: '大学搜题酱', url: '', marker: 'DXUSS', target: 'pool', mode: 'qr', qr_tip: '用「大学搜题酱」App 扫码', password_login: false },
      chaoxing: { name: '学习通', url: '', marker: 'UID', target: 'learner', mode: 'qr', qr_tip: '用「学习通」App 扫码', password_login: true },
      zhihuishu: { name: '智慧树', url: '', marker: 'CASLOGC', target: 'learner', mode: 'window', qr_tip: '', password_login: false },
      welearn: { name: 'WE Learn', url: '', marker: 'x', target: 'learner', mode: 'window', qr_tip: '', password_login: false } };
    if (p === '/api/login/start') { const sid = 's' + Date.now(); logins[sid] = { t0: Date.now(), qr: body.platform === 'dx' || body.platform === 'chaoxing' }; return { sid, mode: logins[sid].qr ? 'qr' : 'window', qr_at: 0, reused: false }; }
    if ((m = p.match(/^\/api\/login\/(\w+)(\/[\w-]+)?$/))) {
      const l = logins[m[1]]; if (!l) return err(404, '会话不存在'); const s = (Date.now() - l.t0) / 1000;
      if (m[2] === '/refresh-qr') return { ok: true, status: 'qr', message: '已换新二维码', qr_at: now() };
      if (m[2] === '/capture') return { status: 'captured', message: '已抓到登录态', cookie_count: 9, marker: 'UID' };
      if (m[2] === '/save') return { target: 'learner', id: nid(learners), cookies: 9 };
      if (m[2] === '/close') return { ok: true };
      if (l.qr) return s < 2 ? { status: 'starting', message: '正在打开页面…', mode: 'qr', cookie_count: 0, alive_seconds: Math.round(s), qr_at: 0 } : s < 9 ? { status: 'waiting', message: '等待扫码', mode: 'qr', cookie_count: 0, alive_seconds: Math.round(s), qr_at: Math.floor(l.t0 / 1000) + 2 } : { status: 'captured', message: '扫码成功', mode: 'qr', cookie_count: 12, alive_seconds: Math.round(s), added: 6, qr_at: Math.floor(l.t0 / 1000) + 2 };
      return { status: s > 4 ? 'captured' : 'waiting', message: s > 4 ? '识别到登录态' : '等待登录', mode: 'window', cookie_count: s > 4 ? 9 : 0, alive_seconds: Math.round(s) };
    }
    if ((m = p.match(/^\/api\/browse\/(\w+)\/(screen|close)$/))) { if (m[2] === 'close') return { ok: true }; return { image: screen(), message: '预览画面（点击 / 滑动会被记录在这里）' + (body && body.op ? ' · 最近操作 ' + body.op : ''), status: 'ok' }; }
    return err(404, '预览模式没有这个接口：' + path);
  }

  const realFetch = window.fetch.bind(window);
  window.fetch = async (input, opt = {}) => {
    const path = typeof input === 'string' ? input : input.url;
    if (!path.startsWith('/api/') && !path.includes('/api/')) return realFetch(input, opt);
    if (opt.signal && opt.signal.aborted) throw new DOMException('Aborted', 'AbortError');
    const body = opt.body ? JSON.parse(opt.body) : undefined;
    const res = await route(path.replace(location.origin, ''), (opt.method || 'GET').toUpperCase(), body);
    if (opt.signal && opt.signal.aborted) throw new DOMException('Aborted', 'AbortError');
    return res instanceof Response ? res : json(res);
  };
})();
