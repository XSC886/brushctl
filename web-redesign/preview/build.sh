#!/bin/sh
# 生成可直接用浏览器打开的预览站：site/ 里是 正式文件 + 模拟数据，正式文件本身不被修改。
set -e
cd "$(dirname "$0")"
mkdir -p site
cp ../style.css ../app.js mock.js mock-after.js site/
sed -e 's#<script src="app.js?v=0"></script>#<script src="mock.js"></script>\n<script src="app.js?v=0"></script>\n<script src="mock-after.js"></script>#' ../index.html > site/index.html
echo "preview site built: $(pwd)/site"
