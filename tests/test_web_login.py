"""
独立浏览器跳转登录（CDP）服务与 REST 路由单元测试

覆盖：
1. 全部 8 个注册平台均具备完整 PlatformLoginConfig 配置
2. Cookie 域名过滤、过期剔除、子域优先级去重与 Header 序列化
3. 平台登录信号判定（含微博 _2Ak 游客 SUB / 小红书 03 游客 web_session 防误判）
4. 纯标准库 RFC 6455 WebSocket 帧编解码与本地假 CDP Server 端到端握手/大数据帧通信
5. WebLoginManager 状态机：主账号自动捕获保存、附加账号自动命名保存、手动 capture_now、关闭窗口自动取消与清理临时目录
6. Flask REST 路由 /api/web-login/* 契约校验（含非本机回环请求拒绝 403）
"""
import base64
import hashlib
import json
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from flask import Flask

import app.credentials as cred_mod
from app.credentials import CredentialManager, PLATFORMS, PRIMARY_ACCOUNT_ID
from app.platforms import create_adapter
from app.routes.api import bp
from app.services.web_login import (
    PLATFORM_LOGIN_CONFIGS,
    WebLoginManager,
    _MinimalWebSocket,
    cdp_get_all_cookies,
    extract_platform_cookies,
    format_cookie_header,
    has_auth_cookie_signal,
)


def _encode_server_ws_frame(payload: bytes, opcode: int = 0x1, fin: bool = True) -> bytes:
    header = bytearray()
    header.append((0x80 if fin else 0x00) | (opcode & 0x0F))
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    return bytes(header) + payload


def _read_client_ws_frame(conn: socket.socket) -> str:
    b1, b2 = conn.recv(2)
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", conn.recv(2))
    elif length == 127:
        (length,) = struct.unpack("!Q", conn.recv(8))
    mask = conn.recv(4) if masked else b""
    buf = bytearray()
    while len(buf) < length:
        chunk = conn.recv(length - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    if masked:
        return bytes(b ^ mask[i & 3] for i, b in enumerate(buf)).decode("utf-8")
    return bytes(buf).decode("utf-8")


class FakeProc:
    """模拟浏览器子进程，用于无真浏览器弹窗的确定性单测"""

    def __init__(self, alive: bool = True):
        self._alive = alive
        self.terminated = False

    def poll(self):
        return None if self._alive else 0

    def terminate(self):
        self.terminated = True
        self._alive = False

    def kill(self):
        self.terminated = True
        self._alive = False

    def wait(self, timeout=None):
        self._alive = False
        return 0


class WebLoginLogicTests(unittest.TestCase):
    def test_all_registered_platforms_have_login_config(self):
        self.assertEqual(set(PLATFORM_LOGIN_CONFIGS.keys()), set(PLATFORMS))
        for pid, cfg in PLATFORM_LOGIN_CONFIGS.items():
            with self.subTest(platform=pid):
                self.assertTrue(cfg.login_url.startswith("https://"))
                self.assertTrue(cfg.cookie_domains)
                self.assertTrue(cfg.hint)

    def test_extract_platform_cookies_filters_domains_expiry_and_priority(self):
        now = 1_800_000_000
        cfg = PLATFORM_LOGIN_CONFIGS["qqmusic"]
        raw = [
            {"name": "uin", "value": "old_broad", "domain": ".qq.com", "path": "/", "expires": now + 3600},
            {"name": "uin", "value": "123456", "domain": "y.qq.com", "path": "/", "expires": now + 3600},
            {"name": "qqmusic_key", "value": "Q_H_L_abc", "domain": ".y.qq.com", "path": "/", "expires": -1},
            {"name": "expired_key", "value": "gone", "domain": "y.qq.com", "path": "/", "expires": now - 10},
            {"name": "other_site", "value": "leak", "domain": ".evilqq.com", "path": "/", "expires": now + 3600},
            {"name": "empty_val", "value": "", "domain": "y.qq.com", "path": "/", "expires": now + 3600},
        ]
        cookies = extract_platform_cookies(raw, cfg, now_ts=now)
        self.assertEqual(cookies, {"uin": "123456", "qqmusic_key": "Q_H_L_abc"})
        self.assertIn("uin=123456", format_cookie_header(cookies))

    def test_auth_signal_rejects_weibo_and_xhs_guest_cookies(self):
        # 微博游客 _2Ak SUB 不应误触发登录
        self.assertFalse(has_auth_cookie_signal("weibo", {"SUB": "_2AkMV123", "SUBP": "0033"}))
        # 微博真实登录 SUB + SUBP + SSOLoginState
        self.assertTrue(
            has_auth_cookie_signal(
                "weibo",
                {"SUB": "_2A25real", "SUBP": "0033real", "SSOLoginState": "1790000000"},
            )
        )

        # 小红书游客 03 开头 web_session 不应误触发登录
        self.assertFalse(has_auth_cookie_signal("xhs", {"a1": "abc", "web_session": "030037guest"}))
        # 小红书带 id_token 或 04 开头或较 baseline 变化后触发
        self.assertTrue(has_auth_cookie_signal("xhs", {"a1": "abc", "web_session": "040069user"}))
        self.assertTrue(
            has_auth_cookie_signal(
                "xhs",
                {"a1": "abc", "web_session": "030037new"},
                baseline={"a1": "abc", "web_session": "030037guest"},
            )
        )

        # GitHub 需 logged_in=yes 且有 dotcom_user
        self.assertFalse(has_auth_cookie_signal("github", {"dotcom_user": "octocat", "logged_in": "no"}))
        self.assertTrue(has_auth_cookie_signal("github", {"dotcom_user": "octocat", "logged_in": "yes"}))

    def test_create_adapter_respects_in_memory_credentials(self):
        adapter = create_adapter("bilibili", credentials={"SESSDATA": "mem_only", "DedeUserID": "42"})
        self.assertIsNotNone(adapter)
        self.assertEqual(adapter._load_cookies(), {"SESSDATA": "mem_only", "DedeUserID": "42"})


class MinimalWebSocketAndCDPTests(unittest.TestCase):
    def test_cdp_websocket_handles_large_payload_and_ping(self):
        """验证纯标准库 WS 客户端可处理 16-bit 扩展长度帧与 Ping/Pong 控制帧"""
        big_cookie_val = "v" * 2000  # 超过 125 字节，强制触发 16-bit extended length
        expected_cookies = [{"name": "SESSDATA", "value": big_cookie_val, "domain": ".bilibili.com"}]

        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(5)
        port = server.getsockname()[1]
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                server.settimeout(0.2)
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    req = conn.recv(4096).decode("iso-8859-1", errors="replace")
                    if req.startswith("GET /json/version "):
                        body = json.dumps(
                            {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/test"}
                        ).encode("utf-8")
                        resp = (
                            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                            + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                            + body
                        )
                        conn.sendall(resp)
                    elif req.startswith("GET /devtools/browser/test "):
                        ws_key = ""
                        for line in req.split("\r\n"):
                            if line.lower().startswith("sec-websocket-key:"):
                                ws_key = line.split(":", 1)[1].strip()
                        accept = base64.b64encode(
                            hashlib.sha1((ws_key + _MinimalWebSocket._GUID).encode("ascii")).digest()
                        ).decode("ascii")
                        conn.sendall(
                            (
                                "HTTP/1.1 101 Switching Protocols\r\n"
                                "Upgrade: websocket\r\n"
                                "Connection: Upgrade\r\n"
                                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                            ).encode("ascii")
                        )
                        cmd = json.loads(_read_client_ws_frame(conn))
                        # 先发一个 Ping 控制帧验证客户端不会阻塞
                        conn.sendall(_encode_server_ws_frame(b"hi", opcode=0x9))
                        # 读走客户端自动回的 Pong
                        _read_client_ws_frame(conn)
                        # 再分片发送大 JSON 响应（测试 FIN=0 + continuation frame）
                        reply = json.dumps({"id": cmd["id"], "result": {"cookies": expected_cookies}}).encode("utf-8")
                        mid = len(reply) // 2
                        conn.sendall(_encode_server_ws_frame(reply[:mid], opcode=0x1, fin=False))
                        conn.sendall(_encode_server_ws_frame(reply[mid:], opcode=0x0, fin=True))

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            cookies = cdp_get_all_cookies(port, timeout=3.0)
            self.assertEqual(cookies, expected_cookies)
        finally:
            stop.set()
            server.close()
            t.join(timeout=2.0)


class WebLoginManagerAndRouteTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._tmp_path = Path(self._tmpdir.name)
        self._orig_dir = cred_mod.CREDENTIALS_DIR
        self._orig_file = cred_mod.ACCOUNTS_FILE
        cred_mod.CREDENTIALS_DIR = self._tmp_path / "credentials"
        cred_mod.ACCOUNTS_FILE = cred_mod.CREDENTIALS_DIR / "accounts.json"

    def tearDown(self):
        cred_mod.CREDENTIALS_DIR = self._orig_dir
        cred_mod.ACCOUNTS_FILE = self._orig_file
        self._tmpdir.cleanup()

    def test_primary_auto_login_saves_cookies_and_closes_browser(self):
        fake_proc = FakeProc(alive=True)
        poll_count = {"n": 0}
        closed_ports = []

        def fake_cookies(_port: int):
            poll_count["n"] += 1
            if poll_count["n"] < 3:
                return [{"name": "buvid3", "value": "guest", "domain": ".bilibili.com"}]
            return [
                {"name": "SESSDATA", "value": "real_sess", "domain": ".bilibili.com"},
                {"name": "DedeUserID", "value": "998877", "domain": ".bilibili.com"},
                {"name": "bili_jct", "value": "csrf_ok", "domain": ".bilibili.com"},
            ]

        def fake_close(port: int):
            closed_ports.append(port)
            fake_proc._alive = False
            return True

        def fake_verify(platform, cookies, force_manual=False):
            self.assertEqual(platform, "bilibili")
            self.assertEqual(cookies["SESSDATA"], "real_sess")
            return {
                "ok": True,
                "login_user": {"uid": "998877", "nickname": "测试UP主"},
                "warning": "",
                "error": "",
            }

        mgr = WebLoginManager(
            browser_finder=lambda: ("/fake/chrome", "Google Chrome"),
            cookie_reader=fake_cookies,
            browser_closer=fake_close,
            verifier=fake_verify,
            timeout_seconds=10.0,
            poll_interval=0.05,
            cdp_ready_timeout=2.0,
        )
        mgr._tmp_root = self._tmp_path / "tmp"

        orig_cfg = PLATFORM_LOGIN_CONFIGS["bilibili"]
        fast_cfg = type(orig_cfg)(**{**orig_cfg.__dict__, "settle_seconds": 0.05})
        with patch.dict(PLATFORM_LOGIN_CONFIGS, {"bilibili": fast_cfg}), \
             patch("app.services.web_login.subprocess.Popen", return_value=fake_proc):
            started = mgr.start("bilibili", target="primary")
            sid = started["session_id"]

            deadline = time.time() + 4.0
            status = started
            while time.time() < deadline:
                status = mgr.get_status(sid)
                if status["status"] in ("done", "error", "cancelled"):
                    break
                time.sleep(0.05)

            self.assertEqual(status["status"], "done")
            self.assertEqual(status["account_id"], PRIMARY_ACCOUNT_ID)
            self.assertEqual(status["login_user"]["nickname"], "测试UP主")
            self.assertEqual(status["cookie_count"], 3)
            self.assertTrue(closed_ports)

            saved = CredentialManager.load_cookies("bilibili")
            self.assertEqual(saved["SESSDATA"], "real_sess")
            self.assertEqual(saved["DedeUserID"], "998877")

    def test_extra_account_auto_names_from_login_user_and_manual_capture(self):
        fake_proc = FakeProc(alive=True)

        def fake_cookies(_port: int):
            return [
                {"name": "MUSIC_U", "value": "extra_u_token", "domain": ".music.163.com"},
                {"name": "__csrf", "value": "csrf1", "domain": ".music.163.com"},
            ]

        def fake_close(_port: int):
            fake_proc._alive = False
            return True

        def fake_verify(platform, cookies, force_manual=False):
            return {
                "ok": True,
                "login_user": {"uid": "555", "nickname": "网易小号"},
                "warning": "",
                "error": "",
            }

        mgr = WebLoginManager(
            browser_finder=lambda: ("/fake/msedge", "Microsoft Edge"),
            cookie_reader=fake_cookies,
            browser_closer=fake_close,
            verifier=fake_verify,
            timeout_seconds=10.0,
            poll_interval=0.05,
            cdp_ready_timeout=2.0,
        )
        mgr._tmp_root = self._tmp_path / "tmp"

        with patch("app.services.web_login.subprocess.Popen", return_value=fake_proc):
            started = mgr.start("netease", target="extra", account_name="")
            sid = started["session_id"]
            # 立即手动触发读取，跳过 settle 等待
            time.sleep(0.1)
            mgr.capture_now(sid)

            deadline = time.time() + 4.0
            status = started
            while time.time() < deadline:
                status = mgr.get_status(sid)
                if status["status"] in ("done", "error", "cancelled"):
                    break
                time.sleep(0.05)

            self.assertEqual(status["status"], "done")
            self.assertEqual(status["target"], "extra")
            self.assertEqual(status["account_name"], "网易小号")
            extras = [a for a in CredentialManager.get_accounts("netease") if a["id"] != PRIMARY_ACCOUNT_ID]
            self.assertEqual(len(extras), 1)
            self.assertEqual(extras[0]["name"], "网易小号")

    def test_window_closed_before_login_cancels_cleanly(self):
        fake_proc = FakeProc(alive=True)
        calls = {"n": 0}

        def fake_cookies(_port: int):
            calls["n"] += 1
            if calls["n"] >= 3:
                fake_proc._alive = False
                raise RuntimeError("browser closed")
            return []

        mgr = WebLoginManager(
            browser_finder=lambda: ("/fake/chrome", "Google Chrome"),
            cookie_reader=fake_cookies,
            browser_closer=lambda _p: True,
            verifier=lambda *a, **kw: {"ok": False},
            timeout_seconds=10.0,
            poll_interval=0.05,
            cdp_ready_timeout=2.0,
        )
        mgr._tmp_root = self._tmp_path / "tmp"

        with patch("app.services.web_login.subprocess.Popen", return_value=fake_proc):
            started = mgr.start("douyin")
            sid = started["session_id"]
            deadline = time.time() + 4.0
            status = started
            while time.time() < deadline:
                status = mgr.get_status(sid)
                if status["status"] in ("cancelled", "error", "done"):
                    break
                time.sleep(0.05)
            self.assertEqual(status["status"], "cancelled")

    def test_rest_routes_enforce_loopback_and_return_expected_payloads(self):
        app = Flask(__name__)
        app.register_blueprint(bp)
        client = app.test_client()

        mock_mgr = MagicMock()
        mock_mgr.get_info.return_value = {"available": True, "browser_name": "Google Chrome", "platforms": {}}
        mock_mgr.start.return_value = {"session_id": "abc123", "status": "launching", "platform": "bilibili"}
        mock_mgr.get_status.return_value = {"session_id": "abc123", "status": "waiting_login"}
        mock_mgr.capture_now.return_value = {"session_id": "abc123", "status": "verifying"}
        mock_mgr.cancel.return_value = {"session_id": "abc123", "status": "cancelled"}

        with patch("app.services.web_login.get_web_login_manager", return_value=mock_mgr):
            # 本机请求成功
            r_info = client.get("/api/web-login/info")
            self.assertEqual(r_info.status_code, 200)
            self.assertTrue(r_info.get_json()["data"]["available"])

            r_start = client.post("/api/web-login/bilibili/start", json={"target": "primary"})
            self.assertEqual(r_start.status_code, 200)
            self.assertEqual(r_start.get_json()["data"]["session_id"], "abc123")

            r_status = client.get("/api/web-login/status?session_id=abc123")
            self.assertEqual(r_status.status_code, 200)
            self.assertEqual(r_status.get_json()["data"]["status"], "waiting_login")

            r_cap = client.post("/api/web-login/capture", json={"session_id": "abc123"})
            self.assertEqual(r_cap.status_code, 200)

            r_cancel = client.post("/api/web-login/cancel", json={"session_id": "abc123"})
            self.assertEqual(r_cancel.status_code, 200)

            # 未知平台返回 404
            r_404 = client.post("/api/web-login/unknown_site/start", json={})
            self.assertEqual(r_404.status_code, 404)

            # 非本机局域网访问拒绝弹窗（403）
            r_remote = client.post(
                "/api/web-login/bilibili/start",
                json={"target": "primary"},
                environ_base={"REMOTE_ADDR": "192.168.1.99"},
            )
            self.assertEqual(r_remote.status_code, 403)
            r_remote_info = client.get(
                "/api/web-login/info",
                environ_base={"REMOTE_ADDR": "192.168.1.99"},
            )
            self.assertFalse(r_remote_info.get_json()["data"]["available"])


if __name__ == "__main__":
    unittest.main()
