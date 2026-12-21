"""搜题酱接口客户端（纯协议，无需浏览器）。

每个 DxstClient 绑定一个号池账号的 cookie 集合；底层共用一条进程级
`httpx.Client` 连接池（见 `_shared_client`），cookie 逐请求传，所以不同账号
之间不会串味。
"""
from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

import httpx

from ..config import get_config
from .sign import sign

# ---- 错误码语义（reverse 自 background/index.js） ----
ERRNO_OK = 0
ERRNO_NOT_LOGIN = {3, 303}
ERRNO_QUOTA = 4002          # 未付费 / 次数用尽 -> 换号
ERRNO_RISK = 410004         # 风控 -> 冷却

# 进程级共享连接池。
#
# 每请求新建 `httpx.Client` 等于每次重做 TCP 握手 + TLS 协商（上游是 https），
# 一章测验 30 题就是 30 次握手。httpx.Client 线程安全，cookies 逐请求传即可共用。
_cli_lock = threading.Lock()
_cli: httpx.Client | None = None


def _shared_client(timeout: float) -> httpx.Client:
    global _cli
    c = _cli
    if c is None:
        with _cli_lock:
            c = _cli
            if c is None:
                c = _cli = httpx.Client(
                    timeout=timeout, follow_redirects=True,
                    limits=httpx.Limits(max_connections=8,
                                        max_keepalive_connections=8,
                                        keepalive_expiry=60.0),
                    headers={"Connection": "keep-alive"},
                )
    return c


def close_shared_client() -> None:
    """进程退出/测试收尾用。"""
    global _cli
    with _cli_lock:
        if _cli is not None:
            try:
                _cli.close()
            finally:
                _cli = None


class DxstError(Exception):
    def __init__(self, errno: int, message: str = "", body: Any = None) -> None:
        super().__init__(f"errNo={errno} {message}")
        self.errno = errno
        self.body = body


@dataclass
class DxstResponse:
    errno: int
    data: Any
    raw: dict

    @property
    def ok(self) -> bool:
        return self.errno == ERRNO_OK


@dataclass
class DxstClient:
    cookies: dict[str, str] = field(default_factory=dict)
    timeout: float = 20.0

    def __post_init__(self) -> None:
        """Cookie 只收 dict，别的形状当场报错。

        为什么必须拦：`httpx` 对**传错的 Cookie 形状不会报错**，它会退化成一个
        字面量 Cookie header。2026-12-10 实测（同一个号、同一个请求）：

            DxstClient(cookies=[{"name":"DXUSS","value":"..."}])
                → 请求头 `Cookie: name=value`
                → 服务端认不出登录态 = 未登录
                → **未登录请求不校验额度**，直接回 errno=0 + 答案
            DxstClient(cookies={"DXUSS": "..."})
                → 请求头 `Cookie: DXUSS=v5mqa51Lo...; HMACCOUNT=...`
                → errno=4002「今日AI解题次数已达上限」

        也就是说：传错形状会拿到**看起来成功、实际是白拿的答案**，把「今天没额度」
        伪装成「一切正常」。上午就是因此报了「30 题全部出答案」，而真实是号池早已
        打光。这类静默失败必须在这里堵死，不能靠调用方自觉。
        """
        ck = self.cookies
        if not ck:
            return
        if not isinstance(ck, dict):
            raise TypeError(
                "DxstClient.cookies 必须是 dict[str, str]（name → value）；"
                f"收到的是 {type(ck).__name__}。"
                "传 list/dict-list 会让 httpx 发出字面量 `Cookie: name=value`，"
                "服务端当成未登录 —— 未登录不校验额度，会把「额度已用尽」伪装成成功。"
                "用 brushctl.protocol.client.cookie_list_to_dict() 转换后再传。")
        bad = [k for k, v in ck.items() if not isinstance(k, str) or not isinstance(v, str)]
        if bad:
            raise TypeError(
                f"DxstClient.cookies 的键值必须都是 str；这些不是：{bad[:5]}")

    # ---------- 底层 ----------

    def _common(self) -> dict[str, Any]:
        c = get_config().dxst
        return {
            "appId": c.app_id,
            "vcname": c.vcname,
            "os": c.os,
            "sourceAppId": c.source_app_id,
            "vc": c.vc,
        }

    def _url(self, path: str) -> str:
        host = get_config().dxst.api_host
        return host + path

    def _request(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
        files: Mapping[str, Any] | None = None,
    ) -> DxstResponse:
        params = dict(params or {})
        body = dict(body or {})
        signed = sign({**self._common(), **params, **body})
        cli = _shared_client(self.timeout)

        try:
            if files is not None:
                data = {**self._common(), **body, **signed}
                # vc 让服务端知道扩展版本，FILE 请求同样要带
                r = cli.post(self._url(path),
                             data={k: str(v) for k, v in data.items()},
                             files=files, headers=self._headers(),
                             cookies=self.cookies, timeout=self.timeout)
            elif method.upper() == "GET":
                q = {**self._common(), **params, **signed}
                r = cli.get(self._url(path),
                            params={k: str(v) for k, v in q.items()},
                            headers=self._headers(),
                            cookies=self.cookies, timeout=self.timeout)
            else:
                data = {**self._common(), **body, **signed}
                r = cli.post(self._url(path),
                             data={k: str(v) for k, v in data.items()},
                             headers=self._headers(),
                             cookies=self.cookies, timeout=self.timeout)
        except httpx.HTTPError as exc:
            # 不包装的话，网络抖动/超时会以 httpx.ConnectTimeout 的身份穿到
            # with_pool，被当成「非 errNo 错误」而不是可轮转错误。
            # 统一包成 DxstError(-1)，上层就能按既定的错误码策略处理。
            raise DxstError(-1, f"{type(exc).__name__}: {exc}") from exc

        if r.status_code == 204:
            return DxstResponse(ERRNO_OK, None, {})
        try:
            js = r.json()
        except Exception as exc:  # noqa: BLE001
            raise DxstError(-1, f"http {r.status_code} not json: {r.text[:200]}") from exc
        errno = int(js.get("errNo", js.get("errno", -1)))
        return DxstResponse(errno, js.get("data"), js)

    @staticmethod
    def _headers() -> dict[str, str]:
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
            ),
            "Origin": "chrome-extension://abkclgdmdkokpdkbpdkoiiemhcaafbkg",
            "Referer": get_config().dxst.api_college_host + "/",
        }

    # ---------- 业务接口 ----------

    def userinfo(self) -> DxstResponse:
        # 必须 POST：www 上 GET /dxapp/pc/userinfo 一律 302（nginx 默认 404 页），
        # POST 才返回 {"errNo":0,"data":{"uid":…,"uname":…,"energy":20,"isGuest":false}}。
        # 未登录时 data 是 uid=0/uname="游客"/isGuest=true，可据此判定 Cookie 失效。
        return self._request("POST", "/dxapp/pc/userinfo")

    # 下面三个必须 POST：www 上非 POST 一律 302 到 nginx 默认页。
    # 接口矩阵：/dxapp/pc/config、/dxapp/pluginvip/pc/status、
    # /dxapp/pc/activity/init、/dxapp/pc/eventreport 都是「POST 200 / 其余 302」。
    def ext_config(self) -> DxstResponse:
        return self._request("POST", "/dxapp/pc/config")

    def vip_status(self) -> DxstResponse:
        return self._request("POST", "/dxapp/pluginvip/pc/status")

    def energy(self) -> DxstResponse:
        return self._request("POST", "/dxapp/pc/activity/init")

    def picsearch(self, image: bytes) -> DxstResponse:
        """截图搜题。picMD5 服务端用于去重缓存。"""
        return self._request(
            "POST", "/dxtools/pc/picsearch",
            body={"picMD5": hashlib.md5(image).hexdigest()},
            files={"image": ("blob", image, "image/jpeg")},
        )

    def solve_exercise(self, question: Mapping[str, Any],
                       image: bytes | None = None) -> DxstResponse:
        """AI 解题。question 字段对齐扩展 handleSolveExercise 的入参。"""
        body = {
            "questionText": question.get("questionText", ""),
            "questionId": question.get("questionId", ""),
            "questionType": question.get("questionType", ""),
            "questionFrom": question.get("questionFrom", ""),
            "ceYanName": question.get("ceYanName", ""),
            "historyResult": question.get("historyResult", ""),
            "options": question.get("options", "[]"),
            "blankNum": question.get("blankNum", 0),
            "llmType": question.get("llmType", ""),
            "exciseUrl": question.get("exciseUrl", ""),
            "chapterName": question.get("chapterName", ""),
            "courseName": question.get("courseName", ""),
            "courseId": question.get("courseId", ""),
            "questionTextHtml": question.get("questionTextHtml", ""),
        }
        files = None
        if image:
            body["picMD5"] = hashlib.md5(image).hexdigest()
            files = {"image": ("blob", image, "image/jpeg")}
        return self._request("POST", "/dxai/submit/exercise/solve", body=body, files=files)


def parse_cookie_header(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def cookie_list_to_dict(items: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    return {str(i["name"]): str(i["value"]) for i in items if i.get("name")}