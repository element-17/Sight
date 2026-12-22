"""
独立浏览器跳转登录服务（本机 Edge / Chrome 隔离会话 + CDP 自动回传）

设计目标：
  - 零额外第三方依赖（纯 Python 标准库 socket/struct/urllib 实现轻量 CDP 客户端），
    源码运行与 PyInstaller 独立打包版均可直接使用，不依赖 Playwright。
  - 使用本机已安装的 Chrome / Edge / Chromium，以临时隔离的 `--user-data-dir`
    启动独立登录窗口：不读取也不影响用户日常浏览器的个人配置与登录态。
  - 用户在原站完成扫码 / 密码 / 验证码登录后，后台通过本机环回 CDP 接口
    `Storage.getCookies` 自动提取包含 `HttpOnly` 在内的完整平台 Cookie，
    使用隔离适配器验证登录态有效后写入 `credentials/accounts.json`（支持主账号
    与附加账号），随即优雅关闭登录窗口，让焦点自然回到 Sight 面板。
"""
from __future__ import annotations

import atexit
import base64
import hashlib
import json
import os
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from app.logging_config import get_logger

logger = get_logger("service.web_login")

from app.credentials import CredentialManager, PRIMARY_ACCOUNT_ID
from app.paths import get_runtime_dir
from app.platforms import create_adapter, reset_adapter, reset_pool


# ==================== 平台登录配置 ====================

@dataclass(frozen=True)
class PlatformLoginConfig:
    """单平台浏览器登录配置"""
    platform_id: str
    login_url: str
    cookie_domains: tuple[str, ...]
    preferred_domains: tuple[str, ...]
    hint: str
    settle_seconds: float = 1.5
    # 触发验证的 Cookie 判定条件：满足 auth_all 全部存在，或 auth_any 任一存在
    auth_cookie_all: tuple[str, ...] = ()
    auth_cookie_any: tuple[str, ...] = ()
    # 可选二次条件：如 QQ 音乐需同时存在 uin，原神需同时存在 uid/mid
    extra_cookie_any: tuple[str, ...] = ()


PLATFORM_LOGIN_CONFIGS: dict[str, PlatformLoginConfig] = {
    "netease": PlatformLoginConfig(
        platform_id="netease",
        login_url="https://music.163.com/",
        cookie_domains=("163.com",),
        preferred_domains=("music.163.com", "163.com"),
        hint="在弹出的网易云音乐页面点击右上角「登录」（支持扫码/短信/密码），登录成功后将自动返回。",
        settle_seconds=1.8,
        auth_cookie_any=("MUSIC_U",),
    ),
    "bilibili": PlatformLoginConfig(
        platform_id="bilibili",
        login_url="https://passport.bilibili.com/login",
        cookie_domains=("bilibili.com",),
        preferred_domains=("www.bilibili.com", "api.bilibili.com", "bilibili.com"),
        hint="在弹出的哔哩哔哩登录页扫码或输入账号密码登录，跳转完成后将自动返回。",
        settle_seconds=2.0,
        auth_cookie_all=("SESSDATA", "DedeUserID"),
    ),
    "douyin": PlatformLoginConfig(
        platform_id="douyin",
        login_url="https://www.douyin.com/",
        cookie_domains=("douyin.com",),
        preferred_domains=("www.douyin.com", "douyin.com"),
        hint="在弹出的抖音页面点击右上角「登录」（支持扫码或手机验证码），登录成功后将自动返回。",
        settle_seconds=2.5,
        auth_cookie_any=("sessionid", "sessionid_ss", "sid_tt"),
    ),
    "qqmusic": PlatformLoginConfig(
        platform_id="qqmusic",
        login_url="https://y.qq.com/",
        cookie_domains=("y.qq.com", "qq.com"),
        preferred_domains=("y.qq.com", "c.y.qq.com", "u.y.qq.com", "qq.com"),
        hint="在弹出的 QQ 音乐页面点击右上角「登录」（支持 QQ 或微信扫码），登录成功后将自动返回。",
        settle_seconds=2.0,
        auth_cookie_any=("qqmusic_key", "qm_keyst", "p_skey"),
        extra_cookie_any=("uin", "wxuin", "p_uin"),
    ),
    "weibo": PlatformLoginConfig(
        platform_id="weibo",
        login_url="https://passport.weibo.com/sso/signin?entry=miniblog&source=miniblog&url=https%3A%2F%2Fweibo.com%2F",
        cookie_domains=("weibo.com",),
        preferred_domains=("weibo.com", "s.weibo.com"),
        hint="在弹出的微博登录页完成扫码或短信登录，跳转回微博首页后将自动返回。",
        settle_seconds=2.2,
        auth_cookie_all=("SUB", "SUBP"),
    ),
    "genshin": PlatformLoginConfig(
        platform_id="genshin",
        login_url="https://www.miyoushe.com/ys/",
        cookie_domains=("mihoyo.com", "miyoushe.com"),
        preferred_domains=("api-takumi.mihoyo.com", "mihoyo.com", "miyoushe.com"),
        hint="在弹出的米游社页面点击右上角「登录」米哈游通行证，登录成功后将自动返回。",
        settle_seconds=2.0,
        auth_cookie_any=("cookie_token_v2", "cookie_token", "ltoken_v2", "ltoken"),
        extra_cookie_any=(
            "account_id_v2",
            "account_id",
            "ltuid_v2",
            "ltuid",
            "account_mid_v2",
            "ltmid_v2",
        ),
    ),
    "xhs": PlatformLoginConfig(
        platform_id="xhs",
        login_url="https://www.xiaohongshu.com/explore",
        cookie_domains=("xiaohongshu.com",),
        preferred_domains=("www.xiaohongshu.com", "edith.xiaohongshu.com", "xiaohongshu.com"),
        hint="在弹出的小红书页面完成扫码或短信登录，登录成功后将自动返回。",
        settle_seconds=2.2,
        auth_cookie_all=("a1", "web_session"),
    ),
    "github": PlatformLoginConfig(
        platform_id="github",
        login_url="https://github.com/login",
        cookie_domains=("github.com",),
        preferred_domains=("github.com",),
        hint="在弹出的 GitHub 页面完成登录即可自动返回（如需 5000 次/小时高配额 API，也可补充粘贴 Personal Access Token）。",
        settle_seconds=1.5,
        auth_cookie_all=("dotcom_user", "logged_in"),
    ),
}

DEFAULT_TIMEOUT_SECONDS = 300
POLL_INTERVAL_SECONDS = 1.0
CDP_READY_TIMEOUT_SECONDS = 20.0
STALE_PROFILE_MAX_AGE_SECONDS = 3600


# ==================== 本机浏览器探测 ====================

def find_chromium_browser() -> tuple[Optional[str], str]:
    """探测本机可用的 Chromium 内核浏览器（Chrome / Edge / Chromium / Brave）"""
    override = os.environ.get("SIGHT_LOGIN_BROWSER", "").strip()
    if override:
        p = Path(override)
        if p.is_file():
            return str(p), p.stem
        resolved = shutil.which(override)
        if resolved:
            return resolved, Path(resolved).stem

    candidates: list[tuple[str, str]] = []
    if sys.platform == "win32":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")
        raw_paths = [
            (os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"), "Google Chrome"),
            (os.path.join(pfx86, "Google", "Chrome", "Application", "chrome.exe"), "Google Chrome"),
            (os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"), "Google Chrome"),
            (os.path.join(pfx86, "Microsoft", "Edge", "Application", "msedge.exe"), "Microsoft Edge"),
            (os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"), "Microsoft Edge"),
            (os.path.join(local, "Microsoft", "Edge", "Application", "msedge.exe"), "Microsoft Edge"),
            (os.path.join(pf, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"), "Brave"),
            (os.path.join(local, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"), "Brave"),
        ]
        for path, name in raw_paths:
            if path and os.path.isfile(path):
                candidates.append((path, name))
        for exe, name in (("chrome", "Google Chrome"), ("msedge", "Microsoft Edge"), ("chromium", "Chromium")):
            found = shutil.which(exe)
            if found:
                candidates.append((found, name))
    elif sys.platform == "darwin":
        raw_paths = [
            ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "Google Chrome"),
            ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", "Microsoft Edge"),
            ("/Applications/Chromium.app/Contents/MacOS/Chromium", "Chromium"),
            ("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser", "Brave"),
        ]
        for path, name in raw_paths:
            if os.path.isfile(path):
                candidates.append((path, name))
    else:
        for exe, name in (
            ("google-chrome", "Google Chrome"),
            ("google-chrome-stable", "Google Chrome"),
            ("microsoft-edge", "Microsoft Edge"),
            ("microsoft-edge-stable", "Microsoft Edge"),
            ("chromium", "Chromium"),
            ("chromium-browser", "Chromium"),
            ("brave-browser", "Brave"),
        ):
            found = shutil.which(exe)
            if found:
                candidates.append((found, name))

    if candidates:
        return candidates[0]
    return None, ""


def _pick_free_port() -> int:
    """从本机环回接口分配一个可用随机端口"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ==================== 轻量纯标准库 CDP WebSocket 客户端 ====================

class CDPError(RuntimeError):
    """Chrome DevTools Protocol 通信异常"""


class _MinimalWebSocket:
    """面向本机 127.0.0.1 CDP 通信的精简 RFC 6455 WebSocket 客户端（零外部依赖）"""

    _GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, ws_url: str, timeout: float = 5.0):
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws":
            raise CDPError(f"不支持的 WebSocket 协议: {parsed.scheme}")
        host = parsed.hostname or "127.0.0.1"
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise CDPError(f"拒绝连接非本机 CDP 地址: {host}")
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()

        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + self._GUID).encode("ascii")).digest()
        ).decode("ascii")

        # 不发送 Origin 头，兼容所有 Chrome / Edge 版本的本机 CDP 握手
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(handshake.encode("ascii"))

        header_raw = self._read_until(b"\r\n\r\n", max_bytes=16384)
        header_text = header_raw.decode("iso-8859-1", errors="replace")
        lines = header_text.split("\r\n")
        if not lines or "101" not in lines[0]:
            self.close()
            raise CDPError(f"CDP WebSocket 握手失败: {lines[0] if lines else '空响应'}")

        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("sec-websocket-accept") != expected_accept:
            self.close()
            raise CDPError("CDP WebSocket 握手校验失败")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise CDPError("CDP WebSocket 连接已断开")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_until(self, marker: bytes, max_bytes: int = 16384) -> bytes:
        while True:
            idx = self._buf.find(marker)
            if idx != -1:
                end = idx + len(marker)
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            if len(self._buf) > max_bytes:
                raise CDPError("CDP HTTP 响应头过长")
            chunk = self._sock.recv(4096)
            if not chunk:
                raise CDPError("CDP 握手阶段连接断开")
            self._buf.extend(chunk)

    def _send_frame(self, opcode: int, payload: bytes):
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = secrets.token_bytes(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str):
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self) -> str:
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._read_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._read_exact(8))
            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x9:  # Ping -> Pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                raise CDPError("CDP WebSocket 对端已关闭")
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "_MinimalWebSocket":
        return self

    def __exit__(self, *_exc):
        self.close()


def _cdp_http_json(port: int, path: str, timeout: float = 2.0) -> Any:
    """访问本机 CDP HTTP 发现端点（绕过系统代理）"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{port}{path}"
    with opener.open(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _cdp_call(ws_url: str, method: str, params: dict | None = None, timeout: float = 5.0) -> dict:
    """向指定 CDP WebSocket 发送单次命令并读取匹配 id 的响应"""
    req_id = 1
    payload = {"id": req_id, "method": method}
    if params:
        payload["params"] = params
    with _MinimalWebSocket(ws_url, timeout=timeout) as ws:
        ws.send_text(json.dumps(payload))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = ws.recv_text()
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise CDPError(str(msg["error"]))
                return msg.get("result") or {}
    raise CDPError(f"CDP 命令超时: {method}")


def cdp_get_all_cookies(port: int, timeout: float = 4.0) -> list[dict]:
    """从本机 CDP 实例读取当前全部 Cookie（包含 HttpOnly / Secure）"""
    # 优先使用 browser-level WebSocket + Storage.getCookies（覆盖全部窗口与标签页）
    try:
        version = _cdp_http_json(port, "/json/version", timeout=min(timeout, 2.0))
        browser_ws = version.get("webSocketDebuggerUrl")
        if browser_ws:
            result = _cdp_call(browser_ws, "Storage.getCookies", timeout=timeout)
            cookies = result.get("cookies")
            if isinstance(cookies, list):
                return cookies
    except Exception:
        pass

    # 回退到首个 page target 的 Network.getAllCookies / Storage.getCookies
    targets = _cdp_http_json(port, "/json/list", timeout=min(timeout, 2.0))
    if not isinstance(targets, list):
        return []
    for target in targets:
        if target.get("type") != "page":
            continue
        page_ws = target.get("webSocketDebuggerUrl")
        if not page_ws:
            continue
        for method in ("Storage.getCookies", "Network.getAllCookies"):
            try:
                result = _cdp_call(page_ws, method, timeout=timeout)
                cookies = result.get("cookies")
                if isinstance(cookies, list):
                    return cookies
            except Exception:
                continue
    return []


def cdp_close_browser(port: int, timeout: float = 2.0) -> bool:
    """尝试通过 CDP Browser.close 优雅关闭浏览器（释放临时目录文件锁）"""
    try:
        version = _cdp_http_json(port, "/json/version", timeout=min(timeout, 1.5))
        browser_ws = version.get("webSocketDebuggerUrl")
        if browser_ws:
            _cdp_call(browser_ws, "Browser.close", timeout=timeout)
            return True
    except Exception:
        pass
    return False


# ==================== Cookie 过滤、匹配与验证 ====================

def _domain_matches(cookie_domain: str, allowed_domain: str) -> bool:
    cd = (cookie_domain or "").strip().lstrip(".").lower()
    ad = (allowed_domain or "").strip().lstrip(".").lower()
    if not cd or not ad:
        return False
    return cd == ad or cd.endswith("." + ad)


def _domain_priority(cookie_domain: str, preferred_domains: tuple[str, ...]) -> tuple[int, int]:
    """计算 Cookie 域名的优先级：命中 preferred_domains 越靠前优先级越高"""
    cd = (cookie_domain or "").strip().lstrip(".").lower()
    for idx, pref in enumerate(preferred_domains):
        p = pref.lstrip(".").lower()
        if cd == p:
            return (len(preferred_domains) - idx + 10, len(cd))
    for idx, pref in enumerate(preferred_domains):
        p = pref.lstrip(".").lower()
        if cd.endswith("." + p):
            return (len(preferred_domains) - idx, len(cd))
    return (0, len(cd))


def extract_platform_cookies(
    raw_cookies: list[dict],
    config: PlatformLoginConfig,
    now_ts: float | None = None,
) -> dict[str, str]:
    """过滤、去重并按域名优先级提取目标平台的 Cookie 字典"""
    now = time.time() if now_ts is None else now_ts
    chosen: dict[str, tuple[tuple[int, int, int, int], str]] = {}

    for c in raw_cookies or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        domain = str(c.get("domain") or "").strip()
        if not any(_domain_matches(domain, ad) for ad in config.cookie_domains):
            continue
        expires = c.get("expires")
        if isinstance(expires, (int, float)) and expires > 0 and expires < now:
            continue
        value = str(c.get("value") or "")
        non_empty = 1 if value else 0
        dom_rank, dom_len = _domain_priority(domain, config.preferred_domains)
        path_val = str(c.get("path") or "/")
        # 根路径 `/` 优先于窄路径
        root_path_bonus = 1 if path_val == "/" else 0
        score = (non_empty, dom_rank, dom_len, root_path_bonus)
        prev = chosen.get(name)
        if prev is None or score > prev[0]:
            chosen[name] = (score, value)

    return {k: v for k, (_, v) in chosen.items() if v}


def format_cookie_header(cookies: dict[str, str]) -> str:
    """序列化为标准 HTTP Cookie 请求头字符串"""
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)


def _cookies_fingerprint(cookies: dict[str, str]) -> str:
    raw = "&".join(f"{k}={cookies[k]}" for k in sorted(cookies))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def has_auth_cookie_signal(
    platform: str,
    cookies: dict[str, str],
    baseline: dict[str, str] | None = None,
) -> bool:
    """快速启发式判断：当前提取到的 Cookie 是否已出现该平台的登录态信号"""
    cfg = PLATFORM_LOGIN_CONFIGS.get(platform)
    if not cfg or not cookies:
        return False

    if cfg.auth_cookie_all and not all(cookies.get(k) for k in cfg.auth_cookie_all):
        return False
    if cfg.auth_cookie_any and not any(cookies.get(k) for k in cfg.auth_cookie_any):
        return False
    if cfg.extra_cookie_any and not any(cookies.get(k) for k in cfg.extra_cookie_any):
        return False

    # 平台专属防游客 Cookie 误判规则
    if platform == "github":
        return str(cookies.get("logged_in", "")).lower() == "yes" and bool(cookies.get("dotcom_user"))

    if platform == "weibo":
        # 微博未登录游客会下发 _2Ak 开头的 SUB；真正登录后通常为 _2A25... 且带 SSOLoginState / ALF / WBPSESS
        sub = cookies.get("SUB", "")
        if sub.startswith("_2Ak") and not (cookies.get("SSOLoginState") or cookies.get("ALF")):
            return False
        if baseline and baseline.get("SUB") == sub and not cookies.get("SSOLoginState"):
            return False
        return True

    if platform == "xhs":
        # 小红书未登录访问首页也可能带游客 web_session（多以 03 开头）；
        # 登录后会出现 id_token，或 web_session 变化 / 以 04 开头
        ws = cookies.get("web_session", "")
        if cookies.get("id_token"):
            return True
        if ws.startswith("04"):
            return True
        if baseline and baseline.get("web_session") and ws != baseline.get("web_session"):
            return True
        return False

    return True


def verify_platform_cookies(
    platform: str,
    cookies: dict[str, str],
    *,
    force_manual: bool = False,
) -> dict:
    """
    使用隔离适配器校验捕获到的 Cookie 是否真实处于登录状态。

    Returns:
        {"ok": bool, "login_user": dict | None, "warning": str, "error": str}
    """
    if not cookies:
        return {"ok": False, "login_user": None, "warning": "", "error": "未捕获到该平台的 Cookie"}

    adapter = create_adapter(platform, credentials=cookies)
    if adapter is None:
        return {"ok": False, "login_user": None, "warning": "", "error": f"未知平台: {platform}"}

    # 小红书：需要排除 guest=True 的游客会话；无 Node.js 时允许凭强登录 Cookie 降级保存
    if platform == "xhs":
        try:
            api_pc = getattr(adapter, "api_pc", None)
            if api_pc is not None:
                success, msg, res = api_pc.get_user_me()
                data = (res or {}).get("data") if isinstance(res, dict) else {}
                data = data if isinstance(data, dict) else {}
                if success and not data.get("guest"):
                    basic = data.get("basic_info") if isinstance(data.get("basic_info"), dict) else data
                    uid = str(basic.get("user_id") or "")
                    if uid:
                        return {
                            "ok": True,
                            "login_user": {
                                "uid": uid,
                                "nickname": str(basic.get("nickname") or ""),
                                "avatarUrl": str(basic.get("images") or basic.get("image") or ""),
                            },
                            "warning": "",
                            "error": "",
                        }
                if data.get("guest"):
                    return {"ok": False, "login_user": None, "warning": "", "error": "当前仍为小红书游客会话，请先完成登录"}
                init_err = getattr(adapter, "_init_error", "") or msg or "登录态未通过验证"
                return {"ok": False, "login_user": None, "warning": "", "error": str(init_err)}

            init_err = getattr(adapter, "_init_error", "")
            if not shutil.which("node") and (cookies.get("id_token") or cookies.get("web_session", "").startswith("04") or force_manual):
                return {
                    "ok": True,
                    "login_user": None,
                    "warning": "已保存小红书登录 Cookie（本机未检测到 Node.js，已跳过在线签名校验）",
                    "error": "",
                }
            return {"ok": False, "login_user": None, "warning": "", "error": init_err or "小红书客户端初始化失败"}
        except Exception as e:
            if not shutil.which("node") and (cookies.get("id_token") or force_manual):
                return {
                    "ok": True,
                    "login_user": None,
                    "warning": f"已保存小红书登录 Cookie（在线校验跳过：{e}）",
                    "error": "",
                }
            return {"ok": False, "login_user": None, "warning": "", "error": str(e)}

    # 原神 / 米游社：使用 get_login_user() 真实请求米游社绑定接口校验 Cookie
    if platform == "genshin":
        try:
            user = adapter.get_login_user()
            if user:
                return {"ok": True, "login_user": user, "warning": "", "error": ""}
            # retcode == 0 但未绑定原神角色：账号本身已登录
            return {
                "ok": True,
                "login_user": None,
                "warning": "米哈游通行证已登录，但该账号下未检测到绑定的原神角色",
                "error": "",
            }
        except Exception as e:
            return {"ok": False, "login_user": None, "warning": "", "error": str(e)}

    # 其余 6 个平台（netease / bilibili / douyin / qqmusic / weibo / github）统一走 test_account()
    try:
        res = adapter.test_account() or {}
        if res.get("ok"):
            return {
                "ok": True,
                "login_user": res.get("login_user"),
                "warning": str(res.get("warning") or ""),
                "error": "",
            }
        return {
            "ok": False,
            "login_user": res.get("login_user"),
            "warning": str(res.get("warning") or ""),
            "error": str(res.get("error") or "凭证未通过在线验证"),
        }
    except Exception as e:
        return {"ok": False, "login_user": None, "warning": "", "error": str(e)}


# ==================== 登录会话状态与管理器 ====================

@dataclass
class _WebLoginSession:
    session_id: str
    platform: str
    platform_name: str
    target: str  # "primary" | "extra"
    account_name: str
    login_url: str
    hint: str
    browser_path: str
    browser_name: str
    port: int
    profile_dir: Path
    status: str = "launching"  # launching | waiting_login | verifying | done | cancelled | error
    stage_text: str = "正在启动独立登录窗口…"
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    cookie_count: int = 0
    account_id: str = ""
    saved_account_name: str = ""
    login_user: Optional[dict] = None
    warning: str = ""
    error: str = ""
    proc: Optional[subprocess.Popen] = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    capture_event: threading.Event = field(default_factory=threading.Event)
    thread: Optional[threading.Thread] = None

    def to_dict(self) -> dict:
        end_ts = self.finished_at or time.time()
        return {
            "session_id": self.session_id,
            "platform": self.platform,
            "platform_name": self.platform_name,
            "target": self.target,
            "account_name": self.saved_account_name or self.account_name,
            "account_id": self.account_id,
            "status": self.status,
            "stage_text": self.stage_text,
            "hint": self.hint,
            "browser_name": self.browser_name,
            "login_url": self.login_url,
            "elapsed_seconds": max(0, int(end_ts - self.started_at)),
            "cookie_count": self.cookie_count,
            "login_user": self.login_user,
            "warning": self.warning,
            "error": self.error,
        }


class WebLoginManager:
    """本机独立浏览器登录会话管理器（单活跃会话，自动清理进程与临时目录）"""

    def __init__(
        self,
        *,
        browser_finder: Callable[[], tuple[Optional[str], str]] = find_chromium_browser,
        cookie_reader: Callable[[int], list[dict]] = cdp_get_all_cookies,
        browser_closer: Callable[[int], bool] = cdp_close_browser,
        verifier: Callable[..., dict] = verify_platform_cookies,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        poll_interval: float = POLL_INTERVAL_SECONDS,
        cdp_ready_timeout: float = CDP_READY_TIMEOUT_SECONDS,
    ):
        self._lock = threading.RLock()
        self._session: Optional[_WebLoginSession] = None
        self._browser_finder = browser_finder
        self._cookie_reader = cookie_reader
        self._browser_closer = browser_closer
        self._verifier = verifier
        self._timeout_seconds = timeout_seconds
        self._poll_interval = poll_interval
        self._cdp_ready_timeout = cdp_ready_timeout
        self._tmp_root = get_runtime_dir() / "tmp"
        self._cleanup_stale_profiles()
        atexit.register(self.shutdown)

    # ── 信息与查询 ──

    def get_info(self) -> dict:
        browser_path, browser_name = self._browser_finder()
        return {
            "available": bool(browser_path),
            "browser_name": browser_name,
            "platforms": {
                pid: {
                    "login_url": cfg.login_url,
                    "hint": cfg.hint,
                }
                for pid, cfg in PLATFORM_LOGIN_CONFIGS.items()
            },
        }

    def get_status(self, session_id: str = "") -> dict:
        with self._lock:
            sess = self._session
            if not sess:
                return {"status": "idle", "session_id": ""}
            if session_id and sess.session_id != session_id:
                return {"status": "idle", "session_id": ""}
            return sess.to_dict()

    # ── 启动 / 手动触发 / 取消 ──

    def start(
        self,
        platform: str,
        *,
        target: str = "primary",
        account_name: str = "",
    ) -> dict:
        if platform not in PLATFORM_LOGIN_CONFIGS:
            raise ValueError(f"不支持的平台: {platform}")
        if target not in ("primary", "extra"):
            raise ValueError(f"无效的账号目标: {target}")

        browser_path, browser_name = self._browser_finder()
        if not browser_path:
            raise RuntimeError(
                "未在本机检测到 Chrome / Edge / Chromium 浏览器，无法弹出独立登录窗口；"
                "请安装 Chrome 或 Edge，或展开下方手动粘贴 Cookie。"
            )

        # 关闭前一个活跃会话，避免残留多个登录窗口
        self.cancel()

        cfg = PLATFORM_LOGIN_CONFIGS[platform]
        session_id = uuid.uuid4().hex[:12]
        port = _pick_free_port()
        self._tmp_root.mkdir(parents=True, exist_ok=True)
        profile_dir = self._tmp_root / f"web_login_{session_id}"
        profile_dir.mkdir(parents=True, exist_ok=True)

        sess = _WebLoginSession(
            session_id=session_id,
            platform=platform,
            platform_name=CredentialManager._get_platform_name(platform),
            target=target,
            account_name=(account_name or "").strip(),
            login_url=cfg.login_url,
            hint=cfg.hint,
            browser_path=browser_path,
            browser_name=browser_name,
            port=port,
            profile_dir=profile_dir,
        )

        cmd = [
            browser_path,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-default-apps",
            "--disable-sync",
            "--new-window",
            "--window-size=1120,780",
            cfg.login_url,
        ]

        try:
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            sess.proc = subprocess.Popen(cmd, **popen_kwargs)
        except Exception as e:
            self._remove_profile_dir(profile_dir)
            raise RuntimeError(f"启动 {browser_name} 失败: {e}") from e

        with self._lock:
            self._session = sess

        logger.info(f"已拉起 {browser_name} 登录 {sess.platform_name}（target={target}, session={session_id}）")

        worker = threading.Thread(
            target=self._monitor_session,
            args=(sess,),
            name=f"web-login-{session_id}",
            daemon=True,
        )
        sess.thread = worker
        worker.start()
        return sess.to_dict()

    def capture_now(self, session_id: str = "") -> dict:
        """用户点击「我已登录，立即读取」时，触发立即读取与保存"""
        with self._lock:
            sess = self._session
            if not sess or (session_id and sess.session_id != session_id):
                raise ValueError("当前没有进行中的登录会话")
            if sess.status in ("done", "cancelled", "error"):
                return sess.to_dict()
            sess.stage_text = "正在立即读取登录状态…"
            sess.capture_event.set()
            return sess.to_dict()

    def cancel(self, session_id: str = "") -> dict:
        """取消当前登录会话并关闭登录窗口"""
        with self._lock:
            sess = self._session
            if not sess or (session_id and sess.session_id != session_id):
                return {"status": "idle", "session_id": ""}
            if sess.status not in ("done", "cancelled", "error"):
                sess.status = "cancelled"
                sess.stage_text = "已取消登录"
                sess.finished_at = time.time()
            sess.stop_event.set()
            worker = sess.thread

        # 尽量等待监控线程完成关闭与目录清理
        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=4.0)
        else:
            self._terminate_browser(sess)
            self._remove_profile_dir(sess.profile_dir)

        with self._lock:
            return sess.to_dict()

    def shutdown(self):
        """进程退出钩子：确保浏览器子进程与临时目录被清理"""
        try:
            self.cancel()
        except Exception:
            pass

    # ── 后台监控主循环 ──

    def _monitor_session(self, sess: _WebLoginSession):
        cfg = PLATFORM_LOGIN_CONFIGS[sess.platform]
        baseline_cookies: Optional[dict[str, str]] = None
        last_verified_fp = ""
        signal_first_seen_at: float = 0.0
        last_snapshot_cookies: dict[str, str] = {}

        try:
            # 阶段 1：等待浏览器 CDP 就绪
            if not self._wait_cdp_ready(sess):
                if sess.stop_event.is_set():
                    return
                with self._lock:
                    if sess.proc and sess.proc.poll() is not None:
                        sess.status = "cancelled"
                        sess.stage_text = "登录窗口已关闭"
                        sess.error = "登录窗口已关闭，未检测到登录成功"
                    else:
                        sess.status = "error"
                        sess.stage_text = "浏览器调试端口连接失败"
                        sess.error = f"未能连接到 {sess.browser_name} 登录窗口，请关闭冲突窗口后重试"
                    sess.finished_at = time.time()
                return

            with self._lock:
                if sess.stop_event.is_set():
                    return
                sess.status = "waiting_login"
                sess.stage_text = f"等待在 {sess.browser_name} 窗口完成 {sess.platform_name} 登录…"

            # 阶段 2：轮询 CDP Cookie，检测登录成功或用户手动触发读取
            cdp_consecutive_errors = 0
            while not sess.stop_event.is_set():
                elapsed = time.time() - sess.started_at
                if elapsed > self._timeout_seconds:
                    with self._lock:
                        sess.status = "error"
                        sess.stage_text = "登录超时"
                        sess.error = f"等待登录超时（超过 {int(self._timeout_seconds)} 秒），请重试"
                        sess.finished_at = time.time()
                    return

                manual_capture = sess.capture_event.is_set()
                if manual_capture:
                    sess.capture_event.clear()

                # 读取当前 Cookie
                try:
                    raw_cookies = self._cookie_reader(sess.port)
                    cdp_consecutive_errors = 0
                except Exception:
                    cdp_consecutive_errors += 1
                    proc_dead = bool(sess.proc and sess.proc.poll() is not None)
                    if proc_dead or cdp_consecutive_errors >= 3:
                        # 窗口被用户关闭：若关闭前一刻已经出现登录信号，尝试挽救一次
                        if last_snapshot_cookies and has_auth_cookie_signal(sess.platform, last_snapshot_cookies, baseline_cookies):
                            if self._try_verify_and_save(sess, last_snapshot_cookies, force_manual=False):
                                return
                        with self._lock:
                            if not sess.stop_event.is_set():
                                sess.status = "cancelled"
                                sess.stage_text = "登录窗口已关闭"
                                sess.error = "登录窗口已关闭，未检测到登录成功"
                                sess.finished_at = time.time()
                        return
                    sess.stop_event.wait(self._poll_interval)
                    continue

                cookies = extract_platform_cookies(raw_cookies, cfg)
                if cookies:
                    last_snapshot_cookies = cookies
                    if elapsed < 8.0:
                        if baseline_cookies is None:
                            baseline_cookies = dict(cookies)
                        else:
                            # 补录首次加载稍晚写入的游客 Cookie（如小红书 03 开头游客 web_session、微博游客 SUB）
                            if (
                                sess.platform == "xhs"
                                and "web_session" not in baseline_cookies
                                and cookies.get("web_session")
                                and not cookies.get("web_session", "").startswith("04")
                                and not cookies.get("id_token")
                            ):
                                baseline_cookies["web_session"] = cookies["web_session"]
                            elif (
                                sess.platform == "weibo"
                                and "SUB" not in baseline_cookies
                                and cookies.get("SUB", "").startswith("_2Ak")
                            ):
                                baseline_cookies["SUB"] = cookies["SUB"]

                if manual_capture:
                    if not cookies:
                        with self._lock:
                            sess.status = "waiting_login"
                            sess.stage_text = f"暂未读取到 {sess.platform_name} 登录 Cookie，请先完成登录后再试"
                            sess.error = ""
                    else:
                        if self._try_verify_and_save(sess, cookies, force_manual=True):
                            return
                        with self._lock:
                            sess.status = "waiting_login"
                            sess.stage_text = (
                                f"已读取到 {len(cookies)} 个 Cookie，但尚未通过登录校验"
                                + (f"（{sess.error}）" if sess.error else "")
                                + "，请确认原页面已登录完成"
                            )
                    sess.stop_event.wait(self._poll_interval)
                    continue

                # 自动检测登录信号
                if has_auth_cookie_signal(sess.platform, cookies, baseline_cookies):
                    now = time.time()
                    if signal_first_seen_at == 0.0:
                        signal_first_seen_at = now
                        with self._lock:
                            sess.stage_text = "检测到登录态变化，等待页面同步完整凭证…"
                    elif now - signal_first_seen_at >= cfg.settle_seconds:
                        fp = _cookies_fingerprint(cookies)
                        if fp != last_verified_fp:
                            last_verified_fp = fp
                            if self._try_verify_and_save(sess, cookies, force_manual=False):
                                return
                            with self._lock:
                                if not sess.stop_event.is_set():
                                    sess.status = "waiting_login"
                                    sess.stage_text = f"等待在 {sess.browser_name} 窗口完成 {sess.platform_name} 登录…"
                else:
                    signal_first_seen_at = 0.0

                # 兼顾停止事件和手动立即捕获事件，支持秒级唤醒
                self._wait_next_tick(sess)

        except Exception as e:
            with self._lock:
                if sess.status not in ("done", "cancelled"):
                    sess.status = "error"
                    sess.stage_text = "登录流程发生异常"
                    sess.error = str(e)
                    sess.finished_at = time.time()
        finally:
            self._terminate_browser(sess)
            self._remove_profile_dir(sess.profile_dir)

    def _wait_next_tick(self, sess: _WebLoginSession):
        deadline = time.monotonic() + self._poll_interval
        while time.monotonic() < deadline:
            if sess.stop_event.is_set() or sess.capture_event.is_set():
                return
            time.sleep(min(0.15, max(0.0, deadline - time.monotonic())))

    def _wait_cdp_ready(self, sess: _WebLoginSession) -> bool:
        deadline = time.monotonic() + self._cdp_ready_timeout
        while time.monotonic() < deadline and not sess.stop_event.is_set():
            if sess.proc and sess.proc.poll() is not None:
                return False
            try:
                self._cookie_reader(sess.port)
                return True
            except Exception:
                time.sleep(0.25)
        return False

    def _try_verify_and_save(
        self,
        sess: _WebLoginSession,
        cookies: dict[str, str],
        *,
        force_manual: bool,
    ) -> bool:
        with self._lock:
            sess.status = "verifying"
            sess.stage_text = f"正在校验 {sess.platform_name} 登录凭证…"
            sess.error = ""

        result = self._verifier(sess.platform, cookies, force_manual=force_manual)
        if not result.get("ok"):
            with self._lock:
                sess.error = str(result.get("error") or "登录凭证校验未通过")
            return False

        cookie_str = format_cookie_header(cookies)
        login_user = result.get("login_user")
        warning = str(result.get("warning") or "")

        # 持久化到 credentials/accounts.json 并重建适配器池
        if sess.target == "extra":
            effective_name = sess.account_name
            if not effective_name and isinstance(login_user, dict):
                effective_name = str(login_user.get("nickname") or login_user.get("uid") or "").strip()
            record = CredentialManager.add_account(sess.platform, cookie_str, name=effective_name)
            reset_pool(sess.platform)
            account_id = record["id"]
            saved_name = record["name"]
        else:
            CredentialManager.save_cookies(sess.platform, cookie_str)
            reset_adapter(sess.platform)
            reset_pool(sess.platform)
            account_id = PRIMARY_ACCOUNT_ID
            saved_name = "主账号"

        who = ""
        if isinstance(login_user, dict):
            who = str(login_user.get("nickname") or login_user.get("uid") or "")

        with self._lock:
            sess.status = "done"
            sess.cookie_count = len(cookies)
            sess.account_id = account_id
            sess.saved_account_name = saved_name
            sess.login_user = login_user if isinstance(login_user, dict) else None
            sess.warning = warning
            sess.error = ""
            sess.stage_text = (
                f"登录成功（{who}）" if who else "登录成功，凭证已自动保存"
            )
            sess.finished_at = time.time()

        logger.success(
            f"{sess.platform_name} 登录成功并保存"
            f"（target={sess.target}, account={saved_name}, cookies={len(cookies)}"
            + (f", user={who}" if who else "")
            + "）"
        )
        return True

    # ── 进程与临时目录清理 ──

    def _terminate_browser(self, sess: _WebLoginSession):
        proc = sess.proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                self._browser_closer(sess.port)
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
        except Exception:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
        finally:
            sess.proc = None

    @staticmethod
    def _remove_profile_dir(profile_dir: Path):
        if not profile_dir or not profile_dir.exists():
            return
        # Windows 上浏览器刚退出时文件句柄可能延迟几百毫秒释放
        for _ in range(8):
            try:
                shutil.rmtree(profile_dir)
                return
            except OSError:
                time.sleep(0.25)
        shutil.rmtree(profile_dir, ignore_errors=True)

    def _cleanup_stale_profiles(self):
        """清理异常退出遗留的旧临时浏览器配置目录"""
        try:
            if not self._tmp_root.exists():
                return
            now = time.time()
            for item in self._tmp_root.glob("web_login_*"):
                if not item.is_dir():
                    continue
                try:
                    if now - item.stat().st_mtime > STALE_PROFILE_MAX_AGE_SECONDS:
                        shutil.rmtree(item, ignore_errors=True)
                except OSError:
                    pass
        except Exception:
            pass


# ==================== 全局单例 ====================

_manager: Optional[WebLoginManager] = None
_manager_lock = threading.Lock()


def get_web_login_manager() -> WebLoginManager:
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                _manager = WebLoginManager()
    return _manager
