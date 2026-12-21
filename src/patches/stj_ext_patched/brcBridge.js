// brcBridge.js —— brushctl 补丁注入：页面 postMessage <-> chrome.runtime.sendMessage
// 由 farm/driver.py 的 call_extension() 使用。找不到这个文件说明补丁没打。
(() => {
  if (window.__brcBridge) return;
  window.__brcBridge = 1;
  window.addEventListener("message", (e) => {
    const d = e.data;
    if (!d || d.__brc !== 1 || e.source !== window) return;
    try {
      chrome.runtime.sendMessage(d.msg, (res) => {
        const err = (chrome.runtime.lastError && chrome.runtime.lastError.message) || null;
        window.postMessage({__brc_res: d.id, data: res === undefined ? null : res, err}, "*");
      });
    } catch (err) {
      window.postMessage({__brc_res: d.id, data: null, err: String(err)}, "*");
    }
  });
})();
