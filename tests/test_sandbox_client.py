"""Tests for the zero-dependency StateSet Sandbox HTTP client."""

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from agent_builds.sandbox_client import (
    SandboxApiError,
    SandboxClient,
    encode_shell_script,
    normalize_base_url,
    resolve_config,
    validate_workspace_path,
)
from mock_sandbox_server import MockSandboxServer


class _StubHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body, headers=None):
        raw = (
            json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else body
        )
        self.send_response(status)
        if isinstance(body, (dict, list)):
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.server.requests.append(
            ("GET", self.path, {k.lower(): v for k, v in self.headers.items()}, None)
        )
        if self.path == "/health":
            return self._send(200, dict(status="ok"))
        if self.path == "/api/v1/fail-500":
            return self._send(500, dict(error=dict(code="INTERNAL", message="boom")))
        return self._send(404, dict(error=dict(code="NOT_FOUND", message="missing")))

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        self.server.requests.append(
            ("POST", self.path, {k.lower(): v for k, v in self.headers.items()}, body)
        )
        if self.path == "/api/v1/sandbox/create":
            return self._send(201, dict(sandbox_id="sb-test-1", status="running"))
        if self.path == "/api/v1/sandbox/sb-test-1/files":
            for entry in body.get("files", []):
                self.server.files[entry["path"]] = base64.b64decode(entry["content"])
            return self._send(
                200, dict(success=True, files_written=len(body.get("files", [])))
            )
        if self.path == "/api/v1/sandbox/sb-test-1/execute":
            # Reassemble parts in memory to verify chunked upload protocol
            parts = sorted(k for k in self.server.files if "/part-" in k)
            if parts:
                combined = b"".join(self.server.files[p] for p in parts)
                self.server.files["/workspace/big.bin"] = combined
                for p in parts:
                    del self.server.files[p]
            return self._send(200, dict(exit_code=0, stdout="ok", stderr=""))
        if self.path == "/api/v1/rate-limit":
            return self._send(
                429,
                dict(error=dict(code="RATE_LIMITED", message="slow down")),
                {"Retry-After": "7"},
            )
        if self.path == "/api/v1/unknown-409":
            return self._send(
                409,
                dict(
                    error=dict(
                        code="CONFLICT",
                        message="unconfirmed",
                        details=dict(outcome="unknown", may_have_executed=True),
                    )
                ),
            )
        if self.path == "/api/v1/server-error":
            return self._send(
                502,
                dict(error=dict(code="BAD_GATEWAY", message="upstream lost")),
                {"x-request-id": "req-42"},
            )
        return self._send(
            404, dict(error=dict(code="NOT_FOUND", message="unknown route"))
        )


class SandboxClientTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        self.server.requests = []
        self.server.files = {}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.url = "http://{}:{}".format(host, port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_url_and_path_validation(self):
        self.assertEqual(
            normalize_base_url("https://api.sandbox.stateset.app/api/v1/"),
            "https://api.sandbox.stateset.app",
        )
        self.assertEqual(
            normalize_base_url("http://127.0.0.1:8080/api"), "http://127.0.0.1:8080"
        )
        with self.assertRaises(ValueError):
            normalize_base_url("http://evil.example.com")
        with self.assertRaises(ValueError):
            normalize_base_url("file:///etc/passwd")

        self.assertEqual(
            validate_workspace_path("/workspace/src//main.rs"), "/workspace/src/main.rs"
        )
        with self.assertRaises(ValueError):
            validate_workspace_path("/etc/passwd")
        with self.assertRaises(ValueError):
            validate_workspace_path("/workspace/../etc/passwd")
        with self.assertRaises(ValueError):
            validate_workspace_path("/workspace/bad\nname")

        argv = encode_shell_script("echo line1\necho line2\n")
        self.assertEqual(argv[:2], ["bash", "-lc"])
        self.assertNotIn("\n", argv[2])

    def test_auth_headers_idempotency_and_outcome_classification(self):
        client = SandboxClient(
            base_url=self.url, api_key="sk-test-key", org_id="org-99"
        )
        self.assertEqual(client.health()["status"], "ok")
        created = client.create_sandbox(
            dict(template="rust"), idempotency_key="idem-123"
        )
        self.assertEqual(created["sandbox_id"], "sb-test-1")

        _, _, headers, _ = self.server.requests[-1]
        self.assertEqual(headers.get("authorization"), "ApiKey sk-test-key")
        self.assertEqual(headers.get("x-org-id"), "org-99")
        self.assertEqual(headers.get("idempotency-key"), "idem-123")

        # Definite 429 rejection -> outcome_unknown is False, retry_after parsed
        with self.assertRaises(SandboxApiError) as ctx:
            client.request_json("POST", "/rate-limit", body={})
        self.assertEqual(ctx.exception.status, 429)
        self.assertFalse(ctx.exception.outcome_unknown)
        self.assertEqual(ctx.exception.retry_after, 7.0)

        # 409 with explicit outcome=unknown -> outcome_unknown is True!
        with self.assertRaises(SandboxApiError) as ctx:
            client.request_json("POST", "/unknown-409", body={})
        self.assertTrue(ctx.exception.outcome_unknown)

        # 502 on POST -> outcome_unknown is True; 500 on GET -> outcome_unknown is False
        with self.assertRaises(SandboxApiError) as ctx:
            client.request_json("POST", "/server-error", body={})
        self.assertTrue(ctx.exception.outcome_unknown)
        self.assertEqual(ctx.exception.request_id, "req-42")
        with self.assertRaises(SandboxApiError) as ctx:
            client.request_json("GET", "/fail-500")
        self.assertFalse(ctx.exception.outcome_unknown)

        # Missing API key fails fast without network call
        no_key = SandboxClient(base_url=self.url, api_key="")
        with self.assertRaises(SandboxApiError) as ctx:
            no_key.create_sandbox()
        self.assertEqual(ctx.exception.code, "AUTH_REQUIRED")
        self.assertFalse(ctx.exception.outcome_unknown)

    def test_chunked_upload_splits_and_reassembles(self):
        client = SandboxClient(base_url=self.url, api_key="sk-test-key")
        payload = b"0123456789abcdef" * 200  # 3200 bytes
        receipt = client.upload_bytes(
            "sb-test-1", "/workspace/big.bin", payload, chunk_bytes=1000
        )
        self.assertEqual(receipt["chunks"], 4)
        self.assertEqual(receipt["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(self.server.files["/workspace/big.bin"], payload)

    def test_resolve_config_honors_env_precedence_and_stateset_cli_profile_fallback(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "stateset-sandbox-nodejs"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.json").write_text(
                json.dumps(
                    dict(
                        activeProfile="prod",
                        profiles=dict(
                            default=dict(
                                apiKey="sk-default",
                                apiUrl="https://default.sandbox.example.com",
                            ),
                            prod=dict(
                                apiKey="sk-prod-from-cli",
                                apiUrl="https://prod.sandbox.example.com/api/v1",
                            ),
                        ),
                    )
                ),
                encoding="utf-8",
            )
            # 1. Reads activeProfile when env vars are unset
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}, clear=True):
                cfg = resolve_config()
                self.assertEqual(cfg["api_key"], "sk-prod-from-cli")
                self.assertEqual(cfg["base_url"], "https://prod.sandbox.example.com")

            # 2. STATESET_PROFILE selects another named profile
            with mock.patch.dict(
                os.environ,
                {"XDG_CONFIG_HOME": tmp, "STATESET_PROFILE": "default"},
                clear=True,
            ):
                cfg = resolve_config()
                self.assertEqual(cfg["api_key"], "sk-default")
                self.assertEqual(cfg["base_url"], "https://default.sandbox.example.com")

            # 3. Explicit env vars (including STATESET_API_URL) override CLI profile
            with mock.patch.dict(
                os.environ,
                {
                    "XDG_CONFIG_HOME": tmp,
                    "STATESET_API_KEY": "sk-env-override",
                    "STATESET_API_URL": "https://env.sandbox.example.com/api/v1",
                },
                clear=True,
            ):
                cfg = resolve_config()
                self.assertEqual(cfg["api_key"], "sk-env-override")
                self.assertEqual(cfg["base_url"], "https://env.sandbox.example.com")

            # 4. Explicit empty api_key="" prevents fallback (safe for tests)
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}, clear=True):
                cfg = resolve_config(api_key="")
                self.assertEqual(cfg["api_key"], "")

    def test_list_sandboxes_by_session_filters_active_and_session(self):
        with MockSandboxServer() as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            sid_a = "11111111-1111-5111-8111-111111111111"
            sid_b = "22222222-2222-5222-8222-222222222222"
            sb1 = client.create_sandbox(dict(session_id=sid_a))["sandbox_id"]
            sb2 = client.create_sandbox(dict(session_id=sid_a))["sandbox_id"]
            sb3 = client.create_sandbox(dict(session_id=sid_b))["sandbox_id"]
            client.stop_sandbox(sb2)

            active_a = client.list_sandboxes_by_session(sid_a, active_only=True)
            self.assertEqual([s["sandbox_id"] for s in active_a], [sb1])

            all_a = client.list_sandboxes_by_session(sid_a, active_only=False)
            self.assertEqual(sorted(s["sandbox_id"] for s in all_a), sorted([sb1, sb2]))

            active_b = client.list_sandboxes_by_session(sid_b, active_only=True)
            self.assertEqual([s["sandbox_id"] for s in active_b], [sb3])

    def test_pool_overview_reads_warm_pool_status(self):
        with MockSandboxServer() as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            overview = client.pool_overview()
            self.assertTrue(overview["enabled"])
            self.assertEqual(overview["summary"]["ready"], 3)
            self.assertEqual(len(overview["profiles"]), 2)
            self.assertEqual(overview["metrics"]["totalHits"], 7)


if __name__ == "__main__":
    unittest.main()
