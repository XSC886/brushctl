/* 仅预览：二维码是 <img src>，不走 fetch，这里用本地画的假二维码代替；并加一条「预览模式」标记。 */
showQr = function (sid) { const img = $('#login-qr'); img.onerror = null; img.src = window.__mockQr(); };
(function () {
  const b = document.createElement('div');
  b.textContent = '预览 · 模拟数据';
  b.style.cssText = 'position:fixed;right:6px;bottom:calc(var(--tab-h,0px) + var(--safe-b,0px) + 4px);z-index:5;font:10px/1 sans-serif;padding:3px 8px;border-radius:8px;background:#4a74b5;color:#fff;opacity:.9;pointer-events:none';
  document.body.append(b);
})();
