"""
统一日志系统单元测试与回归守卫

覆盖：
1. setup_logging() 多通道（控制台 / LogHub / sight.log / error.log / fetch_YYYYMMDD.log）分级与延迟创建
2. redact_sensitive() 敏感凭证脱敏与非敏感排查字段防误伤
3. infer_source() 自动模块来源映射
4. 标准库 logging 与 Werkzeug 访问日志（轮询静默 + 状态码分级）桥接
5. /api/logs/meta、/api/logs/recent（含 level/source 过滤）与 /api/logs/stream 接口
6. AST 静态守卫：确保 app/ 与 run.py 非 __main__ 路径无遗留裸 print()
"""
import ast
import io
import logging
import tempfile
import unittest
from pathlib import Path

from app import create_app
from app.logging_config import (
    get_logger,
    get_logging_status,
    infer_source,
    redact_sensitive,
    reset_logging_for_tests,
    setup_logging,
)
from app.routes.common import _log_fetch
from app.services.log_hub import get_log_hub


class TestLoggingSystem(unittest.TestCase):
    def setUp(self):
        reset_logging_for_tests()
        get_log_hub().clear()

    def tearDown(self):
        reset_logging_for_tests()
        get_log_hub().clear()
        setup_logging(force=True, enable_file=False)

    def test_console_hub_and_file_sinks_level_separation(self):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir)
            setup_logging(
                force=True,
                level="INFO",
                file_level="DEBUG",
                hub_level="DEBUG",
                enable_file=True,
                log_dir=log_dir,
                console_stream=buf,
            )

            log = get_logger("platform.bilibili")
            log.debug("缓存命中明细")
            log.info("拉取完成")
            log.warning("触发频率限制")

            # error.log 延迟创建：尚未出现 ERROR 不应存在
            self.assertFalse((log_dir / "error.log").exists())

            log.error("重试耗尽最终失败")

            # 控制台仅包含 INFO+，不含 DEBUG
            console_out = buf.getvalue()
            self.assertNotIn("缓存命中明细", console_out)
            self.assertIn("拉取完成", console_out)
            self.assertIn("触发频率限制", console_out)
            self.assertIn("重试耗尽最终失败", console_out)
            self.assertIn("platform.bilibili", console_out)

            # LogHub 包含 DEBUG+ 且携带真实级别与规范 source
            entries = get_log_hub().since(0)
            by_text = {e["text"]: e for e in entries}
            self.assertEqual(by_text["缓存命中明细"]["level"], "debug")
            self.assertEqual(by_text["拉取完成"]["level"], "info")
            self.assertEqual(by_text["触发频率限制"]["level"], "warn")
            self.assertEqual(by_text["重试耗尽最终失败"]["level"], "error")
            self.assertEqual(by_text["拉取完成"]["source"], "platform.bilibili")

            # 释放文件句柄前读取文件内容
            sight_text = (log_dir / "sight.log").read_text(encoding="utf-8")
            error_text = (log_dir / "error.log").read_text(encoding="utf-8")
            self.assertIn("缓存命中明细", sight_text)
            self.assertIn("重试耗尽最终失败", sight_text)
            self.assertNotIn("拉取完成", error_text)
            self.assertIn("重试耗尽最终失败", error_text)

            reset_logging_for_tests()

    def test_fetch_audit_writes_daily_file_and_single_hub_entry(self):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir)
            setup_logging(
                force=True,
                level="INFO",
                file_level="DEBUG",
                hub_level="DEBUG",
                enable_file=True,
                log_dir=log_dir,
                console_stream=buf,
            )

            _log_fetch("GET /all", "netease", "1619827859", True, 123.4, "")
            _log_fetch(
                "GET /all",
                "bilibili",
                "42",
                False,
                15.0,
                "auth_expired: SESSDATA=secret_cookie_value_999",
            )

            fetch_files = list(log_dir.glob("fetch_*.log"))
            self.assertEqual(len(fetch_files), 1)
            fetch_content = fetch_files[0].read_text(encoding="utf-8")
            self.assertIn("GET /all | netease", fetch_content)
            self.assertIn("SESSDATA=***", fetch_content)
            self.assertNotIn("secret_cookie_value_999", fetch_content)

            hub_entries = get_log_hub().since(0)
            fetch_hub = [e for e in hub_entries if e["source"].startswith("fetch:")]
            self.assertEqual(len(fetch_hub), 2)
            self.assertEqual(fetch_hub[0]["level"], "success")
            self.assertEqual(fetch_hub[0]["source"], "fetch:netease")
            self.assertEqual(fetch_hub[1]["level"], "error")
            self.assertNotIn("secret_cookie_value_999", fetch_hub[1]["text"])

            reset_logging_for_tests()

    def test_redact_sensitive_preserves_safe_identifiers(self):
        raw = (
            "Authorization: Bearer abcdef1234567890 | "
            "SESSDATA=my_super_secret_sess | "
            "MUSIC_U=music_secret_token_888 | "
            "api_key=sk-1234567890abcdef123456 | "
            "lsv2_pt_1234abcdef567890 | "
            "AIzaSyDummyKey1234567890abcd | "
            "uid=1619827859 has_session=True session=sess_bili_1"
        )
        masked = redact_sensitive(raw)
        self.assertIn("Authorization: Bearer ***", masked)
        self.assertIn("SESSDATA=***", masked)
        self.assertIn("MUSIC_U=***", masked)
        self.assertNotIn("my_super_secret_sess", masked)
        self.assertNotIn("music_secret_token_888", masked)
        self.assertNotIn("1234567890abcdef123456", masked)
        self.assertNotIn("abcdef567890", masked)
        self.assertNotIn("DummyKey1234567890abcd", masked)
        # 排查用字段不应被误伤
        self.assertIn("uid=1619827859", masked)
        self.assertIn("has_session=True", masked)
        self.assertIn("session=sess_bili_1", masked)

    def test_infer_source_mappings(self):
        self.assertEqual(infer_source("app.platforms.douyin.ref_dy_apis.douyin_api"), "platform.douyin")
        self.assertEqual(infer_source("ref_xhs_pc.auth"), "platform.xhs")
        self.assertEqual(infer_source("app.services.timeline"), "service.timeline")
        self.assertEqual(infer_source("app.agent.runner"), "agent")
        self.assertEqual(infer_source("werkzeug"), "http")
        self.assertEqual(infer_source("__main__"), "system")

    def test_stdlib_and_werkzeug_bridge_filtering(self):
        buf = io.StringIO()
        setup_logging(
            force=True,
            level="INFO",
            hub_level="DEBUG",
            enable_file=False,
            access_log=False,
            console_stream=buf,
        )

        wz = logging.getLogger("werkzeug")
        # 高频轮询 200：直接丢弃
        wz.info('127.0.0.1 - - [22/Dec/2026 22:45:10] "GET /api/logs/recent?limit=500 HTTP/1.1" 200 -')
        wz.info('127.0.0.1 - - [22/Dec/2026 22:45:10] "GET /api/graph/expand/status HTTP/1.1" 200 -')
        # 业务 200（access_log=False）：降为 DEBUG（进 LogHub 但不打控制台）
        wz.info('127.0.0.1 - - [22/Dec/2026 22:45:10] "GET /api/platforms HTTP/1.1" 200 -')
        # 404 -> WARN；500 -> ERROR（均打控制台 + LogHub）
        wz.info('127.0.0.1 - - [22/Dec/2026 22:45:11] "GET /api/missing HTTP/1.1" 404 -')
        wz.info('127.0.0.1 - - [22/Dec/2026 22:45:12] "POST /api/crash HTTP/1.1" 500 -')

        entries = get_log_hub().since(0)
        texts = [e["text"] for e in entries]
        self.assertFalse(any("/api/logs/recent" in t for t in texts))
        self.assertFalse(any("/api/graph/expand/status" in t for t in texts))

        by_text = {e["text"]: e for e in entries}
        self.assertEqual(by_text["GET /api/platforms -> 200"]["level"], "debug")
        self.assertEqual(by_text["GET /api/missing -> 404"]["level"], "warn")
        self.assertEqual(by_text["POST /api/crash -> 500"]["level"], "error")
        self.assertEqual(by_text["POST /api/crash -> 500"]["source"], "http")

        console_out = buf.getvalue()
        self.assertNotIn("GET /api/platforms -> 200", console_out)
        self.assertIn("GET /api/missing -> 404", console_out)
        self.assertIn("POST /api/crash -> 500", console_out)

    def test_logs_routes_recent_filter_and_meta(self):
        app = create_app()
        client = app.test_client()
        get_log_hub().clear()

        get_logger("platform.xhs").debug("debug-only-item")
        get_logger("platform.xhs").warning("warn-xhs-item")
        get_logger("agent").error("error-agent-item")

        resp_all = client.get("/api/logs/recent?limit=50")
        self.assertEqual(resp_all.status_code, 200)
        entries_all = resp_all.get_json()["data"]["entries"]
        self.assertGreaterEqual(len(entries_all), 3)

        resp_err = client.get("/api/logs/recent?level=error")
        entries_err = resp_err.get_json()["data"]["entries"]
        self.assertTrue(entries_err)
        self.assertTrue(all(e["level"] == "error" for e in entries_err))

        resp_xhs = client.get("/api/logs/recent?source=platform.xhs&level=warn")
        entries_xhs = resp_xhs.get_json()["data"]["entries"]
        self.assertEqual(len(entries_xhs), 1)
        self.assertEqual(entries_xhs[0]["text"], "warn-xhs-item")

        resp_meta = client.get("/api/logs/meta")
        self.assertEqual(resp_meta.status_code, 200)
        meta = resp_meta.get_json()["data"]
        self.assertIn("console_level", meta)
        self.assertIn("buffer_capacity", meta)
        self.assertIn("files", meta)
        self.assertTrue(get_logging_status()["configured"])

    def test_no_raw_print_calls_in_runtime_code(self):
        """AST 静态守卫：确保 app/ 与 run.py 非 __main__ 业务代码中不存在裸 print()。"""
        repo_root = Path(__file__).resolve().parent.parent
        targets = [repo_root / "run.py"] + [
            p
            for p in sorted((repo_root / "app").rglob("*.py"))
            if "__pycache__" not in p.parts
        ]
        violations: list[str] = []

        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))

            def _walk(node: ast.AST):
                if isinstance(node, ast.If):
                    test = node.test
                    if (
                        isinstance(test, ast.Compare)
                        and isinstance(test.left, ast.Name)
                        and test.left.id == "__name__"
                        and len(test.comparators) == 1
                        and isinstance(test.comparators[0], ast.Constant)
                        and test.comparators[0].value == "__main__"
                    ):
                        return
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "print"
                ):
                    rel = path.relative_to(repo_root).as_posix()
                    violations.append(f"{rel}:{node.lineno}")
                for child in ast.iter_child_nodes(node):
                    _walk(child)

            _walk(tree)

        self.assertEqual(
            violations,
            [],
            f"检测到未走统一日志模块的裸 print() 调用: {', '.join(violations)}",
        )


if __name__ == "__main__":
    unittest.main()
