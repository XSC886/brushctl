# 项目文件路径

注：公开仓库不包含 `src/data.seed/brushctl.sqlite3`（种子数据库）、`src/data.seed/quiz_bank.json`
（题库）和本地部署用的 `config.docker.yaml`（请从 `config.docker.example.yaml` 复制）；
下面仍保留它们的位置说明。

格式：路径  # 简要说明。patches 下的一百多个 js 是搜题酱扩展的页面脚本，只在目录上统一说明。

```
brushctl-docker/
    ├── src  # 源码根目录
    │   ├── brushctl  # 主程序包
    │   │   ├── api  # HTTP 接口层
    │   │   │   ├── __init__.py
    │   │   │   ├── app.py  # FastAPI 全部路由：面板数据、任务、号池、学习者、课程、鉴权
    │   │   │   ├── browse.py  # 「打开浏览器」：独立无界面 Chromium，截图并转发点击/滑动/输入
    │   │   │   ├── login.py  # 添加账号向导：扫码 / 粘贴 Cookie
    │   │   │   └── profiles.py  # 浏览器档案体积统计与清理
    │   │   ├── engine  # 任务调度与执行
    │   │   │   ├── __init__.py
    │   │   │   ├── chapter_completion.py  # 章节完成情况落库与判定
    │   │   │   ├── scheduler.py  # 任务队列：领取、租约、按槽位分发、重试
    │   │   │   └── tasks.py  # 刷课主流程：视频、直播回放、PDF、外链、章节测验、进度上报
    │   │   ├── farm  # 浏览器自动化（超星等平台）
    │   │   │   ├── __init__.py
    │   │   │   ├── answer.py  # 答案来源：本地题库 / 搜题酱
    │   │   │   ├── browser.py  # Playwright 浏览器槽位：启动 Chromium、注入 Cookie、开页
    │   │   │   ├── cdnfix.py  # 静态资源加载补丁（CDN / 字体）
    │   │   │   ├── chaoxing.py  # 超星核心操作：进课程、读目录、开章节、读任务点
    │   │   │   ├── cxdec.py  # 超星加密参数解密
    │   │   │   ├── cxfix.py  # 超星页面行为修正补丁
    │   │   │   ├── driver.py  # 通用页面驱动：等待、点击、取值
    │   │   │   ├── pdfmod.py  # PDF 类任务点处理
    │   │   │   ├── qbank.py  # 题库匹配与索引
    │   │   │   ├── quiz.py  # 章节测验自动作答
    │   │   │   ├── scan.py  # 扫课程列表、深扫、刷新任务点进度（扫课用 slot96）
    │   │   │   ├── sidebar.py  # 课程页左侧目录与导航操作
    │   │   │   ├── video.py  # 视频任务点：播放、倍速、续播、上报进度
    │   │   │   └── videoquiz.py  # 视频内弹题处理
    │   │   ├── gateway  # 本地网关
    │   │   │   ├── __init__.py
    │   │   │   └── dxst_proxy.py  # 搜题酱反向代理（只允许本机，给浏览器扩展用）
    │   │   ├── pool  # 号池（搜题酱账号池）
    │   │   │   ├── __init__.py
    │   │   │   └── quota.py  # 号池额度：借号、冷却、4002 打光记账
    │   │   ├── protocol  # 搜题酱协议
    │   │   │   ├── __init__.py
    │   │   │   ├── client.py  # 搜题酱 HTTP 客户端（userinfo / solve）
    │   │   │   ├── crypto.py  # 协议加密
    │   │   │   └── sign.py  # 请求签名
    │   │   ├── web  # 面板前端（构建时打进镜像，无需打包）
    │   │   │   ├── app.js  # 面板全部前端逻辑：渲染、轮询、接口调用
    │   │   │   ├── index.html  # 面板页面骨架
    │   │   │   └── style.css  # 面板样式（含手机端卡片式布局）
    │   │   ├── __init__.py  # 包初始化、版本号
    │   │   ├── __main__.py  # python -m brushctl 入口
    │   │   ├── cli.py  # 命令行子命令（serve / run / scan 等）
    │   │   ├── config.py  # 读取 yaml 配置并转成对象（含手写解析兜底）
    │   │   ├── db.py  # SQLite 建表与查询封装（学习者、课程、任务、号池、事件）
    │   │   └── desktop.py  # 桌面端兼容逻辑（本地起浏览器相关）
    │   ├── data.seed  # 首次启动的种子数据
    │   │   ├── lib
    │   │   │   └── TyprMd5.js  # 超星字体反混淆脚本
    │   │   ├── brushctl.sqlite3  # 空库模板
    │   │   ├── cxfont_table.json  # 超星字体混淆映射表
    │   │   ├── font_fix.json  # 字体修正表
    │   │   └── quiz_bank.json  # 内置题库
    │   ├── patches
    │   │   └── stj_ext_patched
    │   │       ├── lib
    │   │       │   └── TyprMd5.js
    │   │       ├── static
    │   │       │   └── background
    │   │       │       └── index.js
    │   │       ├── tabs
    │   │       │   ├── index.03bd2557.css
    │   │       │   ├── index.52e022fc.js
    │   │       │   ├── index.c9a1637f.css
    │   │       │   ├── index.html
    │   │       │   ├── unsupported.2fe40a79.js
    │   │       │   ├── unsupported.bf7f110a.css
    │   │       │   └── unsupported.html
    │   │       ├── aegisInject.3033925e.js
    │   │       ├── arrow-right.0c40b924.png
    │   │       ├── arrow-right.0e77cfd1.png
    │   │       ├── arrow-right.19ffa63e.png
    │   │       ├── avatar.00e05259.png
    │   │       ├── banner-gift.ec7380b2.png
    │   │       ├── bg1.570b752b.png
    │   │       ├── bg1.8b71b0ae.png
    │   │       ├── bg2.05594e3c.png
    │   │       ├── bg2.0f968867.png
    │   │       ├── bg3.0cd54998.png
    │   │       ├── bg3.118cc93e.png
    │   │       ├── bk.19771d80.jpg
    │   │       ├── brcBridge.js
    │   │       ├── brush-course-icon-vip.1112ad76.png
    │   │       ├── brush-course-icon.6dbc9fd4.png
    │   │       ├── brushCx.ac53035b.js
    │   │       ├── calculator-class-icon.29477e00.svg
    │   │       ├── capture-search-loading.6ebb3eaf.png
    │   │       ├── carouse1.69efbf1c.png
    │   │       ├── carouse3.e25904a7.png
    │   │       ├── carouse4.952099fb.png
    │   │       ├── carouse5.2b632519.png
    │   │       ├── chaoxing_catalog.660df3e7.js
    │   │       ├── chaoxing_classroom_quiz.a0ee7944.js
    │   │       ├── chaoxing_innerbook.d506218a.js
    │   │       ├── chaoxing_plan_media.4fce16b1.js
    │   │       ├── chaoxing_plan_records.16b67c5d.js
    │   │       ├── chaoxing_task_plan.86932b60.js
    │   │       ├── chaoxingBbsReply.ad8dc22d.js
    │   │       ├── close-icon.e9c98a1d.svg
    │   │       ├── close.d7f29c59.png
    │   │       ├── copy-icon2.37e7fe7c.svg
    │   │       ├── copy-icon2.3ce5bb8b.svg
    │   │       ├── cqooc_bridge.8487275c.js
    │   │       ├── crown-icon.e15759db.png
    │   │       ├── cx.0d72b60b.js
    │   │       ├── cxExam.4968e635.js
    │   │       ├── default-link-icon.2fabd9c6.png
    │   │       ├── down.1db39c04.svg
    │   │       ├── download-icon.38d3fe97.png
    │   │       ├── edit-icon.1f2810a2.png
    │   │       ├── empty.03de37c2.png
    │   │       ├── empty.eaabb08d.png
    │   │       ├── enableCopy.b42c53bc.js
    │   │       ├── fifedu_adapt_network_bridge.59846a05.js
    │   │       ├── fifedu_network_bridge.9a8ff99a.js
    │   │       ├── file-class-icon.1f93a3ad.png
    │   │       ├── file_fail.4b080896.png
    │   │       ├── file_icon0.3cfae1f5.png
    │   │       ├── file_icon1.65b2eb9e.svg
    │   │       ├── file_icon2.51729b6a.svg
    │   │       ├── file_icon3.c1d67127.svg
    │   │       ├── file_icon4.0d39c19e.svg
    │   │       ├── file_icon5.0f7cfbd8.svg
    │   │       ├── file_loading.592ab9f0.png
    │   │       ├── gift-icon.63f1a486.png
    │   │       ├── gift-icon.7081dff0.png
    │   │       ├── handle-panel-hide.c665db1e.png
    │   │       ├── help.563b7fa2.svg
    │   │       ├── help.6d46503b.svg
    │   │       ├── history-empty.78b02df2.png
    │   │       ├── hosting-tips.52f9a486.png
    │   │       ├── icon-arrow-huaci.78ab0878.svg
    │   │       ├── icon-arrow-up.4d09a770.svg
    │   │       ├── icon-arrow.6917f8a7.svg
    │   │       ├── icon-banner-faq.a9507230.png
    │   │       ├── icon-btn-right-arrow-grey.930afeb7.png
    │   │       ├── icon-btn-right-arrow.0d903d53.png
    │   │       ├── icon-chat-model-header-close.05dbaf20.png
    │   │       ├── icon-copy.0894a10a.png
    │   │       ├── icon-error.75b31abe.png
    │   │       ├── icon-feedback.9918236d.png
    │   │       ├── icon-feedback_active.2849f968.png
    │   │       ├── icon-loading.6ef182f2.png
    │   │       ├── icon-plugin.5bdde48a.png
    │   │       ├── icon-plugin_active.1f5b268c.png
    │   │       ├── icon-selected.80b45b4d.png
    │   │       ├── icon-stop.88799e87.svg
    │   │       ├── icon-success.52d41fd9.png
    │   │       ├── icon-vip-robot.2a25a8e1.svg
    │   │       ├── icon-vip.790eeb24.png
    │   │       ├── icon-vip_active.ee860466.png
    │   │       ├── icon_arrow.ca0d3d74.png
    │   │       ├── icveSpocBridge.f4da85fc.js
    │   │       ├── icveWorkEditor.4e28e818.js
    │   │       ├── invite-avatar-icon.5c9b2c3f.png
    │   │       ├── invite-avatar-icon.9588c41f.png
    │   │       ├── invite-success-avatar-list2.0028ff6f.png
    │   │       ├── invite-success-avatar-list2.2766f441.png
    │   │       ├── j-t-zs.7dfbf277.png
    │   │       ├── ketangpaiResourcePptFrame.0c5d10ce.js
    │   │       ├── logo-icon.fa58795c.png
    │   │       ├── logo.41395d1b.png
    │   │       ├── logo.c61b9c39.png
    │   │       ├── logo.f20e4e95.png
    │   │       ├── main.7ee886d8.js
    │   │       ├── manifest.json
    │   │       ├── myccr_bridge.ed0840f5.js
    │   │       ├── options.2a742e8f.js
    │   │       ├── options.6978c09e.css
    │   │       ├── options.html
    │   │       ├── ouchn_page_bridge.db1d144e.js
    │   │       ├── ouchn_preview_bridge.7999f53c.js
    │   │       ├── phone_login_guard.fc5938ee.js
    │   │       ├── plugin-activity-bg.66c11b3c.png
    │   │       ├── plugin-activity-bg.bfa1d54b.png
    │   │       ├── quote.32c71e81.svg
    │   │       ├── rectangle.fb6f3566.svg
    │   │       ├── right-icon-active.3b0a9e41.png
    │   │       ├── right-icon-default.cb8c8d7c.png
    │   │       ├── s-p-zs-ac-vip.418f90a5.webp
    │   │       ├── s-p-zs-ac.55d80c4c.webp
    │   │       ├── s-p-zs.89840021.png
    │   │       ├── search-question-icon.a2dc3082.png
    │   │       ├── SideBar.45e5288b.css
    │   │       ├── SideBar.d70b0916.js
    │   │       ├── step1-icon.04f89ba5.png
    │   │       ├── step1-icon.d136168e.png
    │   │       ├── step2-icon.bee18a2b.png
    │   │       ├── step2-icon.ea2b106e.png
    │   │       ├── step3-icon.29ad157e.png
    │   │       ├── step3-icon.bf26c2a1.png
    │   │       ├── step_1.1562ae02.png
    │   │       ├── step_2.71e275b7.png
    │   │       ├── step_3.127f8ed6.png
    │   │       ├── success.fd00dd57.png
    │   │       ├── text-line.459c2827.png
    │   │       ├── textarae-send-btn-vip.4e947593.png
    │   │       ├── textarae-send-btn.48e3d293.png
    │   │       ├── title-left.681b5d20.png
    │   │       ├── title-right.db7185d6.png
    │   │       ├── tools-more-icon.38faaaa2.svg
    │   │       ├── translate-class-icon.aab1f5b3.png
    │   │       ├── txt-file-icon.e71f2a76.svg
    │   │       ├── ulearning_page_bridge.feaed40b.js
    │   │       ├── uName.3d4f3d22.js
    │   │       ├── uName.687ff341.js
    │   │       ├── uooc_page_bridge.102bd4c4.js
    │   │       ├── uxyOralRecorderBridge.fd9d9d6a.js
    │   │       ├── videoplayrate.4e59ba0f.js
    │   │       ├── vip-status.eefd3694.png
    │   │       ├── warn.f9873e18.png
    │   │       ├── web-page-class-icon.87b09b1d.png
    │   │       ├── welearn_course_save.1de37396.js
    │   │       ├── welearn_frame.49ad4d65.js
    │   │       ├── welearn_media_policy.82e7065c.js
    │   │       ├── welearn_page_bridge.1a6874ec.js
    │   │       ├── xtOnline.fe9a1810.js
    │   │       ├── yukeSubjectiveEditor.373f2099.js
    │   │       ├── zgshgzw_bridge.9b4fba3d.js
    │   │       ├── zhs.8da68acf.js
    │   │       ├── zhsIndex.8b2f903d.js
    │   │       ├── zhsPolymasResourcePlayer.e3e0b41a.js
    │   │       ├── zhsSourceDocumentBridge.bad67b94.js
    │   │       ├── zhsWisdomMooc.615aa5db.js
    │   │       └── zjooc_page_bridge.1c6e119e.js
    │   ├── tests  # 测试
    │   │   ├── dashboard.test.cjs  # 面板前端测试
    │   │   ├── test_core.py  # 核心逻辑测试
    │   │   ├── test_fixes.py  # 回归修复测试
    │   │   ├── test_pdf_reader.py  # PDF 阅读器浏览器回归测试
    │   │   ├── test_results.py  # 结果解析测试
    │   │   ├── test_task_queue.py  # 任务队列测试
    │   │   └── test_videoquiz.py  # 视频弹题测试
    │   ├── config.example.yaml  # 配置样例
    │   ├── pyproject.toml  # 打包元数据
    │   └── requirements.txt  # 本地运行用依赖
    ├── volumes  # 预留挂载目录（空）
    ├── .dockerignore  # 构建时排除的路径
    ├── config.docker.yaml  # 运行配置：端口、口令、槽位数、路径（挂进容器当 config.yaml）
    ├── docker-compose.yml  # 容器编排：镜像、端口 127.0.0.1:8787、挂载 /app/data、shm_size
    ├── Dockerfile  # 镜像构建：Playwright 基础镜像 + 依赖 + 代码拷贝
    ├── entrypoint.sh  # 容器启动脚本：清理 Chromium 单例锁后拉起 uvicorn
    ├── FILES.md  # 本文件：项目路径清单
    ├── INSTALL_AI.md  # 给 AI/自动化安装用的步骤说明
    ├── README.md  # 项目说明与用法
    ├── requirements.docker.txt  # 容器用 Python 依赖清单
└── web-redesign/  # 新版前端设计存档（生产前端在 src/brushctl/web/）
```


## 功能位置索引

| 功能 | 文件 | 关键代码 |
|---|---|---|
| 面板接口、鉴权 | `api/app.py` | `/api/*` 路由；`_auth_mw`、`_token_ok` |
| 面板页面与样式 | `web/index.html`、`web/style.css` | 页面骨架、各标签页、响应式样式 |
| 面板交互与轮询 | `web/app.js` | `render*`、`selectTab`、`openLogin`、`pollLogin`、`saveLogin` |
| 添加学习者/扫码/粘贴 Cookie | `api/login.py` | `Session`、`LoginManager`、`_save` |
| 打开浏览器 | `api/browse.py`、`web/app.js` | `BrowseManager.open/screen/close`；前端 `openCourseWindow` 显示画面并转发操作 |
| 浏览器档案统计与清理 | `api/profiles.py` | `list_profiles`、`clean` |
| 任务队列、租约、重试 | `engine/scheduler.py` | `Scheduler.start/_dispatch_due/_claim_due/_run_one/_retry/_finish/reap` |
| 任务类型分发 | `engine/tasks.py` | `handler`、`brush`、`homework`、`exam`、`answer_helper`、`scan_quiz`、`solve_once` |
| 刷课主流程 | `engine/tasks.py` | `_brush_on_page`、`_filter_chapter_queue`、`_chapter_plan_metrics` |
| 课程、目录、章节 | `farm/chaoxing.py` | `open_course`、`chapters`、`open_chapter`、`chapter_tabs`、`switch_tab`、`marks`、`chapter_state` |
| 任务点识别 | `farm/chaoxing.py` | `attaches`、`module_of`、`attach_frames`、`media_tabs`、`attach_fin` |
| 视频播放 | `farm/video.py` | `watch`、`state`、`ensure_playing`、`seek_to` |
| 视频中弹题 | `farm/videoquiz.py` | `make_hook`、`answer_one`、`probe` |
| PDF 任务点 | `farm/pdfmod.py` | `_reader`、`read_all`（在 `_brush_on_page` 中调用） |
| 直播回放 | `engine/tasks.py` | `_brush_on_page` 的 `mod == "live"` 分支：打开回放弹窗、播放、回读目录 |
| 外链任务点 | `engine/tasks.py`、`farm/chaoxing.py` | `_click_current_link`、`click_hyperlink` |
| 章节测验 | `engine/tasks.py`、`farm/quiz.py` | `_chapter_test`、`_quiz_*`；`submit`、`read_result` |
| 答题与题库 | `farm/answer.py`、`farm/qbank.py` | `solve_questions`；`get/put`、`learn_verified`、`import_items`、`export_json` |
| 题库接口 | `api/app.py`、`farm/qbank.py` | `/api/bank*` |
| 章节完成判定 | `engine/chapter_completion.py`、`engine/tasks.py` | `ChapterCompletion`、`plan_chapters`、`_catalog_settle`、`_catalog_once` |
| 号池 | `pool/quota.py` | `AccountPool.acquire/release/list/stats` |
| 搜题酱代理与协议 | `gateway/dxst_proxy.py`、`protocol/client.py` | `proxy`；`DxstClient` |
| 浏览器槽位与 Cookie | `farm/browser.py` | `BrowserSlot`、`SlotPool`、`new_page`、`purge`、`release_clean` |
| 课程扫描 | `farm/scan.py` | `shallow`、`deep`、`job_stat`、`scan_learner`、`scan_course`、`_refresh_job_async` |
| 配置读写 | `config.py`、`config.docker.yaml` | `get_config`、`save_config` |
| 数据库与表结构 | `db.py` | `Database`；learner、course、task、task_event、dx_account、chapter_completion、app_setting |
| 测试 | `tests/` | `test_*.py`（unittest）；`node --test tests/dashboard.test.cjs` |
| 部署与启动 | `Dockerfile`、`docker-compose.yml`、`entrypoint.sh` | 镜像构建、端口映射、启动 uvicorn |
