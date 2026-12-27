from __future__ import annotations

import http.client
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_PATH = ROOT / "human-writing" / "scripts" / "claude_mem.py"
CHECKER_PATH = ROOT / "human-writing" / "scripts" / "check_prose.py"


def _load_bridge():
    spec = importlib.util.spec_from_file_location("claude_mem", BRIDGE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


cm = _load_bridge()


class _RecordedRequest:
    def __init__(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        self.method = method
        self.path = path
        self.headers = headers
        self.body = body


class _MockWorkerState:
    def __init__(self) -> None:
        self.requests: list[_RecordedRequest] = []
        self.handler: Any = None


def _start_mock_server() -> tuple[ThreadingHTTPServer, _MockWorkerState, str]:
    state = _MockWorkerState()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _handle(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            state.requests.append(_RecordedRequest(method, self.path, hdrs, body))

            if state.handler is not None:
                status, extra_headers, raw_body = state.handler(
                    method, self.path, hdrs, body
                )
            else:
                status, extra_headers, raw_body = 200, {}, b'{"ok": true}'

            self.send_response(status)
            has_cl = False
            for hk, hv in extra_headers.items():
                if hk.lower() == "content-length":
                    has_cl = True
                self.send_header(hk, hv)
            if raw_body is not None and not has_cl:
                self.send_header("Content-Length", str(len(raw_body)))
            self.end_headers()
            if raw_body:
                self.wfile.write(raw_body)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host_raw, port = server.server_address[:2]
    host = host_raw.decode("ascii") if isinstance(host_raw, bytes) else str(host_raw)
    return server, state, f"http://{host}:{port}"


class ClaudeMemBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server, self.state, self.base_url = _start_mock_server()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_disabled_by_default_zero_http_and_token_repr_masked(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = cm.resolve_config(workspace_dir=tmpdir, environ={})
            self.assertFalse(cfg.enabled)
            self.assertFalse(cfg.allow_save)
            self.assertFalse(cfg.allow_remote)

            cfg.worker_url = self.base_url
            cfg.token = "super-secret-token-value"
            client = cm.ClaudeMemClient(cfg)

            self.assertNotIn("super-secret-token-value", repr(cfg))
            self.assertNotIn("super-secret-token-value", repr(client))

            self.assertEqual(client.health()["error"], "disabled")
            self.assertEqual(client.search("anything")["error"], "disabled")
            self.assertEqual(
                client.semantic_context("a query longer than twenty chars")["error"],
                "disabled",
            )
            self.assertEqual(client.timeline(query="q")["error"], "disabled")
            self.assertEqual(client.get_observations([1])["error"], "disabled")
            self.assertEqual(client.save_memory("note")["error"], "disabled")
            self.assertEqual(client.record_writing_note("note")["error"], "disabled")
            self.assertEqual(self.state.requests, [])

    def test_health_sends_zero_auth_headers_and_clean_user_agent(self) -> None:
        self.state.handler = lambda _m, _p, _h, _b: (200, {}, b'{"status": "ok"}')
        cfg = cm.ClaudeMemConfig(
            enabled=True,
            worker_url=self.base_url,
            project="hw-proj",
            token="secret-tok-123",
        )
        client = cm.ClaudeMemClient(cfg)
        res = client.health()
        self.assertTrue(res["ok"])
        self.assertEqual(res["health"], {"status": "ok"})
        self.assertEqual(len(self.state.requests), 1)
        req = self.state.requests[0]
        self.assertEqual(req.headers.get("user-agent"), "claude-mem-human-writing/0.1.0")
        self.assertNotIn("authorization", req.headers)
        self.assertNotIn("x-claude-mem-token", req.headers)
        self.assertNotIn("origin", req.headers)
        self.assertNotIn("referer", req.headers)
        self.assertFalse(any(k.startswith("sec-fetch-") for k in req.headers))

        for bad_body, expected_err in (
            (b'{"isError": true}', "health_error"),
            (b'{"ok": false}', "health_error"),
            (b'{"success": false}', "health_error"),
            (b'"not-a-dict"', "malformed_response"),
            (b"[1, 2, 3]", "malformed_response"),
        ):
            self.state.handler = lambda _m, _p, _h, _b, rb=bad_body: (200, {}, rb)
            bad = client.health()
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error"], expected_err)

    def test_search_routes_auth_obs_type_refusals_and_project_isolation(self) -> None:
        self.state.handler = lambda _m, _p, _h, _b: (
            200,
            {},
            json.dumps(
                {
                    "observations": [
                        {"id": 1, "project": "p1", "title": "hit"},
                        {"id": 2, "project": "p2", "title": "foreign"},
                        {"id": 3, "project": None, "title": "null"},
                    ]
                }
            ).encode(),
        )
        client = cm.ClaudeMemClient(
            cm.ClaudeMemConfig(
                enabled=True, worker_url=self.base_url, project="p1", token="tok-abc"
            )
        )
        res = client.search("hit", obs_type="bugfix", result_type="observations")
        self.assertTrue(res["ok"])
        self.assertEqual([r["id"] for r in res["observations"]], [1])
        req = self.state.requests[0]
        self.assertEqual(req.headers.get("x-claude-mem-token"), "tok-abc")
        self.assertEqual(req.headers.get("authorization"), "Bearer tok-abc")
        self.assertIn("obs_type=bugfix", req.path)
        self.assertIn("type=observations", req.path)

        for refusal in (
            b'{"isError": true}',
            b'{"ok": false}',
            b'{"success": false}',
            b'"not-an-object"',
        ):
            self.state.handler = lambda _m, _p, _h, _b, rb=refusal: (200, {}, rb)
            bad = client.search("hit")
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["observations"], [])

    def test_semantic_20_code_point_threshold_and_fallback_disclosure(self) -> None:
        def _handler(
            _method: str, path: str, _hdrs: dict[str, str], _body: bytes
        ) -> tuple[int, dict[str, str], bytes]:
            if path.startswith("/api/search"):
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "observations": [
                                {"id": 10, "project": "proj-a", "title": "short match"},
                                {"id": 11, "project": "other-proj", "title": "leak"},
                            ]
                        }
                    ).encode(),
                )
            if path == "/api/context/semantic":
                payload = {
                    "context": (
                        "## User Prompt #99\n"
                        "**User Prompt #98**\n"
                        "See issue #42 in prose.\n"
                        "| #77 | 2026-12-26 | Real structural observation |\n"
                    ),
                    "count": 1,
                }
                return 200, {}, json.dumps(payload).encode()
            return 404, {}, b"{}"

        self.state.handler = _handler
        client = cm.ClaudeMemClient(
            cm.ClaudeMemConfig(enabled=True, worker_url=self.base_url, project="proj-a")
        )

        blank = client.semantic_context("   ")
        self.assertTrue(blank["ok"])
        self.assertTrue(blank["empty"])
        self.assertEqual(self.state.requests, [])

        # 19 code points -> must fall back to /api/search?format=json without hitting semantic
        short_res = client.semantic_context("1234567890123456789")
        self.assertTrue(short_res["ok"])
        self.assertEqual(short_res["fallback"], "search")
        self.assertEqual([r["id"] for r in short_res["observations"]], [10])
        self.assertTrue(self.state.requests[-1].path.startswith("/api/search?format=json"))

        # 20 Unicode code points (CJK) -> POST /api/context/semantic
        self.state.requests.clear()
        cjk_20 = "中文写作风格测试句子一共二十个汉字长度啊"
        self.assertEqual(len(cjk_20), 20)
        long_res = client.semantic_context(cjk_20)
        self.assertTrue(long_res["ok"])
        self.assertEqual(long_res["count"], 1)
        self.assertIn("Real structural observation", long_res["context"])
        self.assertEqual(long_res["observation_ids"], [77])
        self.assertEqual(self.state.requests[0].method, "POST")
        self.assertEqual(self.state.requests[0].path, "/api/context/semantic")
        sent = json.loads(self.state.requests[0].body.decode())
        self.assertEqual(sent["q"], cjk_20)

    def test_semantic_fallback_on_endpoint_error_vs_zero_fallback_on_security_refusal(
        self,
    ) -> None:
        client = cm.ClaudeMemClient(
            cm.ClaudeMemConfig(enabled=True, worker_url=self.base_url, project="proj-a")
        )

        # Non-security endpoint failure (500 / isError) falls back to search
        def _err_handler(
            _method: str, path: str, _hdrs: dict[str, str], _body: bytes
        ) -> tuple[int, dict[str, str], bytes]:
            if path == "/api/context/semantic":
                return 500, {}, b'{"error": "boom"}'
            return (
                200,
                {},
                json.dumps({"observations": [{"id": 5, "project": "proj-a"}]}).encode(),
            )

        self.state.handler = _err_handler
        res = client.semantic_context("this query is definitely twenty chars or longer")
        self.assertTrue(res["ok"])
        self.assertEqual(res["fallback"], "search")
        self.assertEqual([r["id"] for r in res["observations"]], [5])

        # Security refusals (302 redirect, >1 MiB response) MUST NOT fall back to /api/search
        for status, hdrs, body, expected_err in (
            (302, {"Location": f"{self.base_url}/api/health"}, b"", "redirect_blocked"),
            (
                200,
                {"Content-Length": str(cm.MAX_RESPONSE_BYTES + 1)},
                b"",
                "response_too_large",
            ),
            (200, {"Content-Length": "+10"}, b"{}", "invalid_content_length"),
        ):
            self.state.requests.clear()
            self.state.handler = lambda _m, _p, _h, _b, s=status, hd=hdrs, bd=body: (
                s,
                hd,
                bd,
            )
            refused = client.semantic_context("another query well above twenty chars")
            self.assertFalse(refused["ok"], expected_err)
            self.assertEqual(refused["error"], expected_err)
            self.assertNotIn("fallback", refused)
            self.assertEqual(len(self.state.requests), 1)
            self.assertEqual(self.state.requests[0].path, "/api/context/semantic")

    def test_timeline_xor_is_error_and_structural_id_parsing(self) -> None:
        client = cm.ClaudeMemClient(
            cm.ClaudeMemConfig(enabled=True, worker_url=self.base_url, project="proj-a")
        )

        both = client.timeline(anchor=1, query="q")
        self.assertFalse(both["ok"])
        self.assertEqual(both["error"], "anchor_xor_query_required")
        neither = client.timeline()
        self.assertFalse(neither["ok"])
        bad_anchor = client.timeline(anchor=0)
        self.assertFalse(bad_anchor["ok"])
        self.assertEqual(bad_anchor["error"], "invalid_anchor")
        self.assertEqual(self.state.requests, [])

        # isError: true must fail closed before parsing any IDs
        self.state.handler = lambda _m, _p, _h, _b: (
            200,
            {},
            json.dumps(
                {
                    "isError": True,
                    "content": [{"type": "text", "text": "| #888 | should not parse |"}],
                }
            ).encode(),
        )
        err_res = client.timeline(anchor=50)
        self.assertFalse(err_res["ok"])
        self.assertTrue(err_res["is_error"])
        self.assertEqual(err_res["observation_ids"], [])

        # Ignores User Prompt #<n>, **User Prompt #<n>**, multiline prompt blocks, inline prose #<n>
        self.state.handler = lambda _m, _p, _h, _b: (
            200,
            {},
            json.dumps(
                {
                    "observations": [
                        {"id": 101, "project": "proj-a"},
                        {"obs_id": 104, "project": "proj-a"},
                        {"id": 102, "project": "other-proj"},
                        {"id": 103, "project": None},
                    ],
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "**User Prompt #999**\n"
                                "Investigate issue #998 on line start:\n"
                                "#997 multiline prompt line\n"
                                "- #996 bullet inside prompt block\n"
                                "## User Prompt #995\n"
                                "1. #994 numbered inside prompt block\n"
                                "## Observations\n"
                                "Investigated bug #404 and PR #555 inline.\n"
                                "| #201 | 2026-12-26 | Structural row |\n"
                                "| #" + ("9" * 4500) + " | 2026-12-26 | Oversized ID ignored |\n"
                                "- #203 List item observation\n"
                                "### Observation #202: Structured heading\n"
                            ),
                        }
                    ],
                }
            ).encode(),
        )
        ok_res = client.timeline(query="bug")
        self.assertTrue(ok_res["ok"])
        self.assertEqual(len(ok_res["observations"]), 2)
        self.assertEqual(ok_res["observation_ids"], [101, 104, 201, 203, 202])

    def test_observations_batch_count_access_false_and_id_intersection(self) -> None:
        self.state.handler = lambda _m, _p, _h, _b: (
            200,
            {},
            json.dumps(
                {
                    "observations": [
                        {"id": 1, "project": "proj-a", "text": "ok"},
                        {"id": 2, "project": "proj-b", "text": "foreign"},
                        {"id": 3, "text": "missing project"},
                        {"project": "proj-a", "text": "missing id"},
                        {"id": 999, "project": "proj-a", "text": "unrequested id"},
                    ]
                }
            ).encode(),
        )
        client = cm.ClaudeMemClient(
            cm.ClaudeMemConfig(enabled=True, worker_url=self.base_url, project="proj-a")
        )
        res = client.get_observations([1, 2, 3])
        self.assertTrue(res["ok"])
        self.assertEqual([r["id"] for r in res["observations"]], [1])
        body = json.loads(self.state.requests[0].body.decode())
        self.assertIs(body["countAccess"], False)

    def test_save_memory_defaults_refusals_and_redaction(self) -> None:
        client = cm.ClaudeMemClient(
            cm.ClaudeMemConfig(
                enabled=True,
                worker_url=self.base_url,
                project="proj-a",
                allow_save=False,
            )
        )
        self.assertEqual(client.save_memory("hello")["error"], "save_disabled")
        self.assertEqual(self.state.requests, [])

        client.config.allow_save = True
        self.assertEqual(
            client.save_memory("<private>secret</private>   ")["error"],
            "empty_after_redaction",
        )
        self.assertEqual(self.state.requests, [])

        for refusal_body in (
            b'{"success": false, "error": "quota"}',
            b'{"saved": false}',
            b'{"ok": false}',
            b'{"isError": true}',
        ):
            self.state.handler = lambda _m, _p, _h, _b, rb=refusal_body: (200, {}, rb)
            refused = client.save_memory("valid note")
            self.assertFalse(refused["ok"])
            self.assertFalse(refused["saved"])

        self.state.handler = lambda _m, _p, _h, _b: (
            200,
            {},
            b'{"success": true, "id": 42}',
        )
        saved = client.save_memory(
            "keep <private>hidden</private> token bearer abcdef123456 sk-proj-1234567890ab",
            title="Auth ghp_1234567890abcdef",
            metadata={
                "api_key": "AIzaSyA1234567890abcdefg",
                "note": "xoxb-1234567890-abcdef <private>secret</private>",
            },
        )
        self.assertTrue(saved["ok"])
        self.assertTrue(saved["saved"])
        posted = json.loads(self.state.requests[-1].body.decode())
        self.assertNotIn("hidden", posted["text"])
        self.assertNotIn("abcdef123456", posted["text"])
        self.assertNotIn("sk-proj-1234567890ab", posted["text"])
        self.assertNotIn("ghp_1234567890abcdef", posted["title"])
        self.assertEqual(posted["metadata"]["api_key"], "[REDACTED]")
        self.assertNotIn("xoxb-1234567890-abcdef", posted["metadata"]["note"])
        self.assertNotIn("secret", posted["metadata"]["note"])

        # obs_type scrubbing & metadata pass_exhausted propagation
        self.state.requests.clear()
        self.state.handler = lambda _m, _p, _h, _b: (
            200,
            {},
            b'{"success": true, "id": 43}',
        )
        scrubbed_type = client.save_memory(
            "valid body",
            obs_type="bugfix <private>hidden</private> Bearer tok123456",
        )
        self.assertTrue(scrubbed_type["ok"])
        posted_type = json.loads(self.state.requests[-1].body.decode())["type"]
        self.assertNotIn("hidden", posted_type)
        self.assertNotIn("tok123456", posted_type)

        self.state.requests.clear()
        client.config.max_scrub_passes = 1
        meta_exhausted = client.save_memory(
            "valid body",
            metadata={"note": "<priv<private>x</private>ate>secret</private>"},
        )
        self.assertFalse(meta_exhausted["ok"])
        self.assertFalse(meta_exhausted["saved"])
        self.assertTrue(meta_exhausted["pass_exhausted"])
        self.assertEqual(meta_exhausted["error"], "private_scan_refused")
        self.assertEqual(self.state.requests, [])
        client.config.max_scrub_passes = cm.DEFAULT_MAX_SCRUB_PASSES

        # Cyclic & overly deep metadata fail closed with 0 HTTP calls
        cyclic_meta: dict[str, Any] = {}
        cyclic_meta["self"] = cyclic_meta
        cyc_res = client.save_memory("valid body", metadata=cyclic_meta)
        self.assertFalse(cyc_res["ok"])
        self.assertTrue(cyc_res["truncated"])
        self.assertEqual(cyc_res["error"], "private_scan_refused")

        deep_meta: dict[str, Any] = {"leaf": "ok"}
        for _ in range(cm.MAX_METADATA_DEPTH + 5):
            deep_meta = {"nested": deep_meta}
        deep_res = client.save_memory("valid body", metadata=deep_meta)
        self.assertFalse(deep_res["ok"])
        self.assertTrue(deep_res["truncated"])
        self.assertEqual(deep_res["error"], "private_scan_refused")
        self.assertEqual(self.state.requests, [])

    def test_private_scrubber_linear_time_quotes_provenance_and_600k_caps(self) -> None:
        self.assertEqual(
            cm.strip_private_tags('a<private attr="x>y">secret</private>b'), "ab"
        )
        self.assertEqual(
            cm.strip_private_tags("a<private attr='1<2>3'>secret</private>b"), "ab"
        )
        self.assertEqual(
            cm.strip_private_tags('a<private note="x/">secret</private>b'), "ab"
        )
        self.assertEqual(cm.strip_private_tags('a<private note="x"/>b'), "ab")
        self.assertEqual(
            cm.strip_private_tags("a<private>outer <private>inner</private> tail"),
            "a",
        )
        self.assertEqual(
            cm.strip_private_tags("a<private attr='unclosed>tail"), "a"
        )
        self.assertEqual(cm.strip_private_tags("a</private>b"), "ab")
        self.assertEqual(
            cm.strip_private_tags("<private <private>inner</private>>SECRET</private>"),
            "",
        )
        self.assertEqual(
            cm.strip_private_tags(
                "<private x='1'<private>2</private>>SECRET</private>"
            ),
            "",
        )
        self.assertEqual(
            cm.strip_private_tags(
                "<private>outer </priv<private>x</private>ate> LEAK</private>ok"
            ),
            "ok",
        )
        self.assertEqual(
            cm.strip_private_tags(
                "<private>outer </priv<private>x</private>ate> LEAK"
            ),
            "",
        )
        self.assertEqual(
            cm.strip_private_tags(
                "<priv<private>x</private>ate>inner </priv<private>y</private>ate> ok</private>"
            ),
            " ok",
        )

        exhausted = cm.scrub_private_tags(
            "ok <priv<private>x</private>ate>secret</private>", max_passes=1
        )
        self.assertTrue(exhausted.pass_exhausted)
        self.assertEqual(exhausted.text, "")

        op_capped = cm.scrub_private_tags("abcdef", max_scan_ops=3)
        self.assertTrue(op_capped.truncated)
        self.assertEqual(op_capped.text, "")

        malformed = "<private " * 5000 + "tail"
        t0 = time.monotonic()
        self.assertEqual(cm.strip_private_tags(malformed), "")
        self.assertLess(time.monotonic() - t0, 0.25)

        default_client = cm.ClaudeMemClient(
            cm.ClaudeMemConfig(
                enabled=True,
                allow_save=True,
                worker_url=self.base_url,
                project="proj-a",
            )
        )
        oversized_cases: list[tuple[str, str, str, dict[str, Any] | None]] = [
            ("text", "x" * 600_000, "ok", None),
            ("title", "valid body", "t" * 600_000, None),
            ("meta_key", "valid body", "ok", {"k" * 600_000: "v"}),
            ("meta_val", "valid body", "ok", {"k": "v" * 600_000}),
        ]
        for label, text_val, title_val, meta_val in oversized_cases:
            res = default_client.save_memory(text_val, title=title_val, metadata=meta_val)
            self.assertFalse(res["ok"], label)
            self.assertFalse(res["saved"], label)
            self.assertTrue(res["truncated"], label)
            self.assertEqual(res["error"], "private_scan_refused", label)
        self.assertEqual(self.state.requests, [])

    def test_secret_redaction_and_metadata(self) -> None:
        sample = (
            "bearer tok123456 "
            "sk-ant-1234567890abcd "
            "github_pat_1234567890abcdef "
            "AKIAIOSFODNN7EXAMPLE "
            "-----BEGIN RSA PRIVATE KEY-----\nABC\n-----END RSA PRIVATE KEY-----"
        )
        redacted = cm.redact_secrets(sample)
        for leak in (
            "tok123456",
            "sk-ant-1234567890abcd",
            "github_pat_1234567890abcdef",
            "AKIAIOSFODNN7EXAMPLE",
            "ABC",
        ):
            self.assertNotIn(leak, redacted)

        meta, aborted = cm.redact_metadata(
            {
                "Authorization": "Bearer xyz12345",
                "nested": [{"k": "AIzaSyA1234567890abcdefg"}],
            }
        )
        self.assertFalse(aborted)
        self.assertEqual(meta["Authorization"], "[REDACTED]")
        self.assertEqual(meta["nested"][0]["k"], "[REDACTED]")

    def test_url_revalidation_loopback_remote_and_project_lock(self) -> None:
        self.assertTrue(cm.is_loopback_host("localhost"))
        self.assertTrue(cm.is_loopback_host("127.0.0.42"))
        self.assertTrue(cm.is_loopback_host("::1"))
        self.assertTrue(cm.is_loopback_host("::ffff:127.0.0.1"))
        self.assertFalse(cm.is_loopback_host("192.168.1.5"))
        self.assertFalse(cm.is_loopback_host("2130706433"))
        self.assertFalse(cm.is_loopback_host("127.0.0.1%2eexample.com"))
        self.assertFalse(cm.is_loopback_host("localhost%2eevil.com"))
        self.assertFalse(cm.is_loopback_host("::1%2eexample.com"))

        for bypass_url in (
            "http://127.0.0.1%2eexample.com:37777",
            "http://localhost%2eevil.com:37777",
            "http://[::1%2eexample.com]:37777",
        ):
            self.assertEqual(
                cm.validate_worker_url(bypass_url)[1], "invalid_worker_url"
            )
            bypass_client = cm.ClaudeMemClient(
                cm.ClaudeMemConfig(
                    enabled=True, worker_url=bypass_url, project="proj-a"
                )
            )
            self.assertEqual(bypass_client.health()["error"], "invalid_worker_url")

        self.assertEqual(
            cm.validate_worker_url("http://user:pass@127.0.0.1:37777")[1],
            "invalid_worker_url",
        )
        self.assertEqual(
            cm.validate_worker_url("http://127.0.0.1:37777?x=1")[1],
            "invalid_worker_url",
        )
        self.assertEqual(
            cm.validate_worker_url("http://127.0.0.1:37777\n")[1],
            "invalid_worker_url",
        )
        self.assertEqual(
            cm.validate_worker_url("http://example.com:37777", allow_remote=False)[1],
            "remote_worker_disallowed",
        )
        self.assertEqual(
            cm.validate_worker_url(
                "http://example.com:37777", allow_remote=True, has_token=True
            )[1],
            "remote_https_required",
        )
        self.assertEqual(
            cm.validate_worker_url(
                "https://mem.example.com/", allow_remote=True, has_token=True
            ),
            ("https://mem.example.com", None),
        )

        client = cm.ClaudeMemClient(
            cm.ClaudeMemConfig(
                enabled=True, worker_url=self.base_url, project="proj-a"
            )
        )
        client.config.worker_url = "http://evil.example:37777"
        self.assertEqual(client.health()["error"], "remote_worker_disallowed")
        self.assertEqual(self.state.requests, [])

        with tempfile.TemporaryDirectory() as tmpdir:
            locked_cfg = cm.resolve_config(
                workspace_dir=tmpdir,
                environ={
                    "CLAUDE_MEM_ENABLED": "1",
                    "CLAUDE_MEM_PROJECT": "locked-proj",
                    "CLAUDE_MEM_WORKER_URL": self.base_url,
                },
            )
            locked_client = cm.ClaudeMemClient(locked_cfg)
            mismatch = locked_client.search("test", project="other-proj")
            self.assertFalse(mismatch["ok"])
            self.assertEqual(mismatch["error"], "project_mismatch")
            self.assertEqual(self.state.requests, [])

            for bad_proj in ("", "   ", "bad\nproj"):
                bad_cfg = cm.resolve_config(
                    workspace_dir=tmpdir,
                    environ={
                        "CLAUDE_MEM_ENABLED": "1",
                        "CLAUDE_MEM_PROJECT": bad_proj,
                        "CLAUDE_MEM_WORKER_URL": self.base_url,
                    },
                )
                self.assertEqual(
                    cm.ClaudeMemClient(bad_cfg).search("test")["error"],
                    "invalid_project",
                )

    def test_redirects_proxies_size_caps_and_json_limits(self) -> None:
        client = cm.ClaudeMemClient(
            cm.ClaudeMemConfig(
                enabled=True, worker_url=self.base_url, project="proj-a"
            )
        )

        self.state.handler = lambda _m, _p, _h, _b: (
            302,
            {"Location": f"{self.base_url}/api/health"},
            b"",
        )
        redir = client.health()
        self.assertFalse(redir["ok"])
        self.assertEqual(redir["error"], "redirect_blocked")

        with mock.patch.dict(
            os.environ,
            {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9"},
        ):
            self.state.handler = lambda _m, _p, _h, _b: (200, {}, b'{"status": "ok"}')
            self.assertTrue(client.health()["ok"])

        padded_payload = json.dumps({"status": "ok", "pad": "x" * 46}).encode()
        self.assertEqual(len(padded_payload), 73)
        self.state.handler = lambda _m, _p, _h, _b: (
            200,
            {"Content-Length": ("0" * 21) + "73"},
            padded_payload,
        )
        padded_res = client.health()
        self.assertTrue(padded_res["ok"])
        self.assertEqual(padded_res["health"]["status"], "ok")

        for bad_cl in ("+10", "-1", "9" * 21, "abc"):
            self.state.handler = lambda _m, _p, _h, _b, cl=bad_cl: (
                200,
                {"Content-Length": cl},
                b'{"ok": 1}',
            )
            self.assertEqual(client.health()["error"], "invalid_content_length")

        self.state.handler = lambda _m, _p, _h, _b: (
            200,
            {"Content-Length": str(cm.MAX_RESPONSE_BYTES + 1)},
            b"",
        )
        self.assertEqual(client.health()["error"], "response_too_large")

        # JSON depth > 64 rejected even before RecursionError threshold
        depth_70 = ("[" * 70 + "]" * 70).encode()
        self.state.handler = lambda _m, _p, _h, _b: (200, {}, depth_70)
        self.assertEqual(client.health()["error"], "invalid_json")

        deep = ("[" * 100_000 + "]" * 100_000).encode()
        self.state.handler = lambda _m, _p, _h, _b: (200, {}, deep)
        self.assertEqual(client.health()["error"], "invalid_json")

        huge_int = ('{"n": ' + ("9" * 4500) + "}").encode()
        self.state.handler = lambda _m, _p, _h, _b: (200, {}, huge_int)
        self.assertEqual(client.health()["error"], "invalid_json")

        prev_limit = sys.get_int_max_str_digits()
        try:
            sys.set_int_max_str_digits(0)
            self.assertEqual(client.health()["error"], "invalid_json")
        finally:
            sys.set_int_max_str_digits(prev_limit)

    def test_truncated_stream_and_offline_degradation(self) -> None:
        class _TruncatedResp:
            status = 200
            headers = {"Content-Length": "100"}

            def __enter__(self) -> _TruncatedResp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, _limit: int) -> bytes:
                return b'{"partial": true}'

        class _FakeOpener:
            def open(self, _req: object, timeout: float = 1.0) -> _TruncatedResp:
                return _TruncatedResp()

        with mock.patch.object(
            urllib.request, "build_opener", lambda *_args: _FakeOpener()
        ):
            client = cm.ClaudeMemClient(
                cm.ClaudeMemConfig(enabled=True, project="proj-a")
            )
            self.assertEqual(client.health()["error"], "truncated_response")

        class _ProtoErrOpener:
            def open(self, _req: object, timeout: float = 1.0) -> Any:
                raise http.client.BadStatusLine("garbage")

        with mock.patch.object(
            urllib.request, "build_opener", lambda *_args: _ProtoErrOpener()
        ):
            client = cm.ClaudeMemClient(
                cm.ClaudeMemConfig(enabled=True, project="proj-a")
            )
            proto_res = client.health()
            self.assertFalse(proto_res["ok"])
            self.assertFalse(proto_res["offline"])
            self.assertEqual(proto_res["error"], "http_protocol_error")

        dead_srv, _, _ = _start_mock_server()
        _, dead_port = dead_srv.server_address
        dead_srv.shutdown()
        dead_srv.server_close()

        with tempfile.TemporaryDirectory() as tmpdir:
            offline_client = cm.ClaudeMemClient(
                cm.ClaudeMemConfig(
                    enabled=True,
                    worker_url=f"http://127.0.0.1:{dead_port}",
                    project=cm.derive_project_id(tmpdir),
                    timeout_seconds=1.0,
                )
            )
            res = offline_client.health()
            self.assertFalse(res["ok"])
            self.assertTrue(res["offline"])

        stdio = cm.build_mcp_preset("stdio", project="my-proj")
        self.assertEqual(
            stdio["mcpServers"]["claude-mem"]["command"], cm.LOCAL_MCP_COMMAND[0]
        )
        self.assertEqual(
            stdio["mcpServers"]["claude-mem"]["args"], list(cm.LOCAL_MCP_COMMAND[1:])
        )
        self.assertEqual(
            stdio["mcpServers"]["claude-mem"]["env"]["CLAUDE_MEM_PROJECT"], "my-proj"
        )

        http_preset = cm.build_mcp_preset("http")
        self.assertEqual(
            http_preset["mcpServers"]["claude-mem"]["url"], cm.HOSTED_MCP_URL
        )
        self.assertEqual(
            http_preset["mcpServers"]["claude-mem"]["oauth"]["registrationUrl"],
            cm.HOSTED_OAUTH_REGISTER_URL,
        )

    def test_prose_check_bridge_recall_and_cli_untouched(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(CHECKER_PATH), "-"],
            input="写作先得有东西可写。事实和心意站得住，句子朴素一点也没关系。",
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("未发现这份检查器覆盖的问题", proc.stdout)

        def _handler(
            _method: str, path: str, _hdrs: dict[str, str], _body: bytes
        ) -> tuple[int, dict[str, str], bytes]:
            if path == "/api/memory/save":
                return 200, {}, b'{"success": true, "id": 7}'
            if path == "/api/context/semantic":
                return (
                    200,
                    {},
                    json.dumps(
                        {"context": "| #7 | 2026-12-26 | prose note |", "count": 1}
                    ).encode(),
                )
            if path == "/api/observations/batch":
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "observations": [
                                {"id": 7, "project": "p1", "title": "Detail"}
                            ]
                        }
                    ).encode(),
                )
            return 200, {}, b"{}"

        self.state.handler = _handler
        client = cm.ClaudeMemClient(
            cm.ClaudeMemConfig(
                enabled=True, allow_save=True, worker_url=self.base_url, project="p1"
            )
        )
        save_res = client.record_prose_check(
            proc.stdout, source="sample.md", genre="essay"
        )
        self.assertTrue(save_res["ok"])
        self.assertTrue(save_res["saved"])

        recall_res = client.recall("human writing style memory over twenty chars")
        self.assertTrue(recall_res["ok"])
        self.assertEqual([r["id"] for r in recall_res["observations"]], [7])


if __name__ == "__main__":
    unittest.main()
