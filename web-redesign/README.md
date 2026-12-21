# BrushCtl 新版前端（设计存档）

生产前端在 `src/brushctl/web/`，已经和本目录的设计稿不同，**不要用本目录覆盖生产文件**。

- 本目录的 `index.html` `style.css` `app.js` 是最初的新版前端设计稿，不含模拟数据。
- `preview/` 仅供预览：`mock.js` 是模拟后端，`build.sh` 把正式文件 + 模拟数据拼成 `preview/site/`，本地打开即可预览。