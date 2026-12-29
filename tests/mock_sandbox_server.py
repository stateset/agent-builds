"""Contract-accurate loopback mock StateSet Sandbox v2.18 API server for tests.

Backs each sandbox with a real temporary /workspace directory on disk, executes
sync scripts and simulated cargo processes cleanly, supports CSI snapshots,
CoW repo caches, supervised process logs, artifact downloads, and Mode 2
Managed Swarms without needing network access or external dependencies.
"""

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid


class MockSandboxState:
    def __init__(
        self,
        expected_api_key="sk-mock-stateset",
        enable_snapshots=True,
        enable_repo_caches=True,
        cargo_handler=None,
    ):
        self.expected_api_key = expected_api_key
        self.enable_snapshots = enable_snapshots
        self.enable_repo_caches = enable_repo_caches
        self.cargo_handler = cargo_handler  # optional fn(sandbox_dir, command, env) -> (exit_code, stdout, stderr)
        self.temp = tempfile.TemporaryDirectory(prefix="mock-stateset-sandbox-")
        self.root = Path(self.temp.name)
        self.lock = threading.Lock()
        self.sandboxes = {}  # sb_id -> dict(id, status, workspace, env, stopped, durable)
        self.snapshots = {}  # snap_id -> dict(id, sandbox_id, dir, status)
        self.processes = {}  # (sb_id, proc_id) -> dict(...)
        self.repo_caches = {}  # cache_id -> dict(...)
        self.managed_swarms = {}  # swarm_id -> dict(...)
        self.managed_patch_factory = None  # optional fn(body, state) -> list[dict]
        self.managed_fail_reason = (
            None  # optional str to simulate failed managed worker
        )
        self.requests = []  # list of (method, path)
        self.process_delay = 0.02
        self.pool_overview = dict(
            enabled=True,
            leader=True,
            summary=dict(total=4, ready=3, creating=1, claimed=0),
            profiles=[
                dict(
                    cpus="2",
                    memory="4Gi",
                    isolation="gvisor",
                    target=2,
                    total=2,
                    ready=1,
                    creating=1,
                    claimed=0,
                ),
                dict(
                    cpus="4",
                    memory="8Gi",
                    isolation="gvisor",
                    target=0,
                    total=0,
                    ready=0,
                    creating=0,
                    claimed=0,
                ),
            ],
            metrics=dict(totalHits=7, totalMisses=3, claimConflicts=0, hitRate=0.7),
        )

    def cleanup(self):
        self.temp.cleanup()

    def _new_workspace(self, sb_id, from_dir=None):
        ws = self.root / "sandboxes" / sb_id
        if from_dir is not None and Path(from_dir).is_dir():
            shutil.copytree(str(from_dir), str(ws))
        else:
            ws.mkdir(parents=True, exist_ok=True)
        return ws

    def create_sandbox(self, body):
        sb_id = str(uuid.uuid4())
        ws = self._new_workspace(sb_id)
        session_id = str(body.get("session_id") or uuid.uuid4())
        entry = dict(
            sandbox_id=sb_id,
            id=sb_id,
            session_id=session_id,
            status="running",
            durable=bool(body.get("durable", False)),
            template=body.get("template"),
            cpus=body.get("cpus", "2"),
            memory=body.get("memory", "4Gi"),
            inference=body.get("inference"),
            env=dict(body.get("env") or {}),
            workspace=str(ws),
            stopped=False,
        )
        with self.lock:
            self.sandboxes[sb_id] = entry
        return dict(
            sandbox_id=sb_id,
            session_id=session_id,
            status="running",
            durable=entry["durable"],
        )

    def create_snapshot(self, sb_id, body):
        if not self.enable_snapshots:
            return None, (
                400,
                "FEATURE_DISABLED",
                "Durable snapshots disabled in fixture",
            )
        with self.lock:
            sb = self.sandboxes.get(sb_id)
        if not sb:
            return None, (404, "SANDBOX_NOT_FOUND", "Sandbox not found")
        snap_id = str(uuid.uuid4())
        snap_dir = self.root / "snapshots" / snap_id
        shutil.copytree(sb["workspace"], str(snap_dir))
        # Simulate cargo fetch warming a marker inside /workspace/.cargo and /workspace/target
        (snap_dir / ".cargo").mkdir(parents=True, exist_ok=True)
        (snap_dir / ".cargo" / "warm-marker").write_text(
            "warmed-crates", encoding="utf-8"
        )
        (snap_dir / "target").mkdir(parents=True, exist_ok=True)
        (snap_dir / "target" / "warm.stamp").write_text(
            "warmed-target", encoding="utf-8"
        )
        with self.lock:
            self.snapshots[snap_id] = dict(
                snapshot_id=snap_id,
                id=snap_id,
                sandbox_id=sb_id,
                dir=str(snap_dir),
                status="ready",
            )
        return dict(
            snapshot_id=snap_id, id=snap_id, sandbox_id=sb_id, status="ready"
        ), None

    def fork_from_snapshot(self, sb_id, body):
        snap_id = body.get("snapshot_id")
        with self.lock:
            snap = self.snapshots.get(snap_id)
        if not snap:
            return None, (404, "SNAPSHOT_NOT_FOUND", "Snapshot not found")
        new_id = str(uuid.uuid4())
        ws = self._new_workspace(new_id, from_dir=snap["dir"])
        with self.lock:
            self.sandboxes[new_id] = dict(
                sandbox_id=new_id,
                id=new_id,
                status="running",
                durable=True,
                cpus=body.get("cpus", "2"),
                memory=body.get("memory", "4Gi"),
                env={},
                workspace=str(ws),
                stopped=False,
                forked_from=snap_id,
            )
        return dict(sandbox_id=new_id, status="running", snapshot_id=snap_id), None

    def run_in_workspace(self, sb_id, command, env=None):
        with self.lock:
            sb = self.sandboxes.get(sb_id)
        if not sb or sb["stopped"]:
            return None, (409, "SANDBOX_NOT_RUNNING", "Sandbox is not running")
        ws = sb["workspace"]
        # Rewrite /workspace references inside bash commands to this mock sandbox's temp workspace dir
        merged_env = dict(os.environ)
        merged_env.update(sb.get("env") or {})
        merged_env.update(env or {})
        merged_env["MOCK_WORKSPACE"] = ws
        if isinstance(command, list) and command and command[0] == "cargo":
            if self.cargo_handler is not None:
                code, out, err = self.cargo_handler(Path(ws), command, merged_env)
                return dict(exit_code=code, stdout=out, stderr=err), None
            return self._default_cargo(Path(ws), command, merged_env), None
        argv = (
            list(command)
            if isinstance(command, list)
            else ["bash", "-lc", str(command)]
        )
        if len(argv) >= 3 and argv[0] in ("bash", "sh") and argv[1] in ("-lc", "-c"):
            script = argv[2]
            # Decode our own base64 wrapper so /workspace paths map to the temp workspace dir
            if script.startswith("printf %s ") and "| base64 -d | bash" in script:
                b64 = script[len("printf %s ") :].split(" ", 1)[0]
                decoded = base64.b64decode(b64).decode("utf-8")
                rewritten = decoded.replace("/workspace", ws)
                argv = ["bash", "-lc", rewritten]
            else:
                argv = ["bash", "-lc", script.replace("/workspace", ws)]
        res = subprocess.run(
            argv,
            cwd=ws,
            env=merged_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        return dict(
            exit_code=res.returncode, stdout=res.stdout, stderr=res.stderr
        ), None

    def _default_cargo(self, ws, command, env):
        """Deterministic Rust-build simulator reading real workspace source files."""
        # Fail if any .rs file contains COMPILE_ERROR or TEST_FAIL markers!
        pkg_filter = []
        for idx, arg in enumerate(command):
            if arg == "-p" and idx + 1 < len(command):
                pkg_filter.append(command[idx + 1])
        rs_files = sorted(ws.rglob("*.rs"))
        if pkg_filter:
            filtered = [
                f
                for f in rs_files
                if any(
                    ("/" + p + "/") in ("/" + f.relative_to(ws).as_posix())
                    for p in pkg_filter
                )
            ]
            if filtered:
                rs_files = filtered
        # Check for build artifact request
        if len(command) >= 2 and command[1] == "build":
            profile = "release" if "--release" in command else "debug"
            out_dir = ws / "target" / profile
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "demo-bin").write_bytes(
                b"ELF-MOCK-RUST-BINARY:"
                + (" ".join(pkg_filter or ["workspace"])).encode("utf-8")
            )
        for rs in rs_files:
            rel = rs.relative_to(ws).as_posix()
            text = rs.read_text(encoding="utf-8", errors="replace")
            if "COMPILE_ERROR" in text:
                stderr = (
                    "   Compiling workspace (/workspace)\n"
                    "error[E0308]: mismatched types\n"
                    " --> {}:1:1\n"
                    "error: could not compile due to 1 previous error\n"
                ).format(rel)
                return dict(exit_code=101, stdout="", stderr=stderr)
            if "TEST_FAIL" in text and "test" in command:
                stdout = (
                    "running 2 tests\n"
                    "test smoke::works ... ok\n"
                    "test smoke::broken ... FAILED\n"
                    "test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\n"
                )
                return dict(exit_code=101, stdout=stdout, stderr="")
        warm = (ws / "target" / "warm.stamp").is_file()
        stdout = (
            "   Finished {} (warm={})\n"
            "running 3 tests\n"
            "test unit::a ... ok\n"
            "test unit::b ... ok\n"
            "test unit::c ... ok\n"
            "test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
        ).format(" ".join(command), warm)
        return dict(exit_code=0, stdout=stdout, stderr="")

    def start_process(self, sb_id, body):
        with self.lock:
            sb = self.sandboxes.get(sb_id)
        if not sb or sb["stopped"]:
            return None, (409, "SANDBOX_NOT_RUNNING", "Sandbox not running")
        proc_id = "proc_" + uuid.uuid4().hex[:12]
        entry = dict(
            process_id=proc_id,
            sandbox_id=sb_id,
            name=body.get("name") or proc_id,
            command=body["command"],
            env=dict(body.get("env") or {}),
            status="running",
            exit_code=None,
            stdout=b"",
            stderr=b"",
            killed=False,
        )
        with self.lock:
            self.processes[(sb_id, proc_id)] = entry

        def _worker():
            if self.process_delay > 0:
                time.sleep(self.process_delay)
            with self.lock:
                if entry["killed"]:
                    entry["status"] = "killed"
                    entry["exit_code"] = -15
                    return
            res, err = self.run_in_workspace(sb_id, entry["command"], entry["env"])
            with self.lock:
                if entry["killed"]:
                    entry["status"] = "killed"
                    entry["exit_code"] = -15
                elif err:
                    entry["status"] = "failed"
                    entry["exit_code"] = 1
                    entry["stderr"] = err[2].encode("utf-8")
                else:
                    entry["stdout"] = (res.get("stdout") or "").encode("utf-8")
                    entry["stderr"] = (res.get("stderr") or "").encode("utf-8")
                    entry["exit_code"] = res.get("exit_code", 0)
                    entry["status"] = "exited"

        threading.Thread(target=_worker, daemon=True).start()
        return dict(process_id=proc_id, status="running", name=entry["name"]), None

    def create_managed_swarm(self, body):
        sw_id = "swm_" + uuid.uuid4().hex[:12]
        workers = {}
        patches = []
        raw_workers = body.get("workers") or []
        if not raw_workers and body.get("preset"):
            raw_workers = [dict(id="preset-1", role=body["preset"])]
        for w in raw_workers:
            wid = w["id"]
            workers[wid] = dict(
                id=wid,
                role=w.get("role", "fixer"),
                provider=w.get("provider", "agy"),
                model=w.get("model") or "gemini-4-neon",
                status="running",
                sandbox_id="sb-fix-" + wid[:8],
                started_at="2026-12-29T16:47:14.848Z",
            )
        if self.managed_patch_factory is not None:
            patches = list(self.managed_patch_factory(body, self))
        else:
            default_rel = "crates/core/src/lib.rs"
            default_old = "// COMPILE_ERROR"
            base_sb_id = body.get("base_sandbox_id")
            if base_sb_id and base_sb_id in self.sandboxes:
                ws = Path(self.sandboxes[base_sb_id]["workspace"])
                for candidate in sorted(ws.rglob("*.rs")):
                    text = candidate.read_text(encoding="utf-8", errors="replace")
                    lines = text.splitlines()
                    if lines:
                        default_rel = candidate.relative_to(ws).as_posix()
                        default_old = lines[0]
                        break
            for idx, w in enumerate(raw_workers):
                wid = w["id"]
                if idx == 0:
                    patches.append(
                        dict(
                            worker_id=wid,
                            files=[default_rel],
                            patch=(
                                "diff --git a/{p} b/{p}\n"
                                "--- a/{p}\n"
                                "+++ b/{p}\n"
                                "@@ -1 +1 @@\n"
                                "-{old}\n"
                                "+pub fn fixed() -> i32 {{ 42 }}\n"
                            ).format(p=default_rel, old=default_old),
                        )
                    )
        require_approval = bool(
            body.get("require_wave_approval") or body.get("wave_gates")
        )
        forked = bool(body.get("base_sandbox_id") and body.get("fork_from_base"))
        sandbox_pool = dict(
            max_width=max(1, len(workers)),
            pool_size=max(1, len(workers)),
            base_sandbox_id=body.get("base_sandbox_id"),
            base_snapshot_id=("workspace-snapshot-" + sw_id[-8:] if forked else None),
            forked=forked,
            keep_sandboxes=bool(body.get("keep_sandboxes", False)),
        )
        entry = dict(
            id=sw_id,
            status="running",
            request=body,
            workers=workers,
            patches=patches,
            sandbox_pool=sandbox_pool,
            steering_notes=[],
            require_approval=require_approval,
            approved=False,
            cancelled=False,
        )
        with self.lock:
            self.managed_swarms[sw_id] = entry

        def _finish():
            time.sleep(max(0.02, self.process_delay))
            with self.lock:
                if entry["cancelled"]:
                    return
                if entry["require_approval"] and not entry["approved"]:
                    entry["status"] = "awaiting_approval"
                    return
                fail_reason = self.managed_fail_reason
                if fail_reason:
                    for w in entry["workers"].values():
                        w["status"] = "failed"
                        w["exit_code"] = 1
                        w["output"] = ""
                        w["error"] = fail_reason
                        w["attempts"] = 1
                        w["completed_at"] = "2026-12-29T16:48:15.443Z"
                        w["duration_ms"] = 60595
                        w["tokens"] = dict(
                            input_tokens=0, output_tokens=0, total_tokens=0
                        )
                        w["cost_usd"] = 0.0
                    entry["status"] = "failed"
                    entry["error"] = fail_reason
                    entry["patches"] = []
                    return
                for w in entry["workers"].values():
                    w["status"] = "completed"
                    w["exit_code"] = 0
                    w["summary"] = "Verified fix: cargo test passed"
                    w["output"] = "Verified fix: cargo test passed\n"
                    w["error"] = None
                    w["attempts"] = 1
                    w["completed_at"] = "2026-12-29T16:47:27.348Z"
                    w["duration_ms"] = 12500
                    w["tokens"] = dict(
                        input_tokens=800, output_tokens=400, total_tokens=1200
                    )
                    w["cost_usd"] = 0.05
                entry["status"] = "completed"

        threading.Thread(target=_finish, daemon=True).start()
        return dict(id=sw_id, status="running", workers=workers)


def _make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, status, payload):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_error(self, status, code, message):
            self._send_json(status, dict(error=dict(code=code, message=message)))

        def _auth_ok(self):
            auth = self.headers.get("Authorization", "")
            if auth != "ApiKey " + state.expected_api_key:
                self._send_error(401, "AUTH_INVALID_CREDENTIALS", "Invalid API key")
                return False
            return True

        def _read_json(self):
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            with state.lock:
                state.requests.append(("GET", path))

            if path == "/health":
                return self._send_json(200, dict(status="ok", version="2.18.0-mock"))
            if not self._auth_ok():
                return
            if path == "/api/v1/templates/rust":
                return self._send_json(
                    200,
                    dict(
                        id="rust",
                        name="Rust",
                        config=dict(
                            image="stateset/sandbox-rust:latest",
                            cpus="2",
                            memory="4Gi",
                        ),
                    ),
                )

            if path == "/api/v1/pool/overview":
                if state.pool_overview is None:
                    return self._send_error(
                        404, "NOT_FOUND", "Warm pool overview disabled"
                    )
                return self._send_json(200, state.pool_overview)

            if path == "/api/v1/sandboxes":
                limit = max(1, min(100, int((qs.get("limit") or ["20"])[0])))
                offset = max(0, int((qs.get("offset") or ["0"])[0]))
                state_filter = None
                if qs.get("state"):
                    state_filter = {
                        s.strip().lower()
                        for s in qs["state"][0].split(",")
                        if s.strip()
                    }
                with state.lock:
                    rows = []
                    for sb_id, sb in state.sandboxes.items():
                        cur_status = "stopped" if sb["stopped"] else sb["status"]
                        if state_filter and cur_status.lower() not in state_filter:
                            continue
                        rows.append(
                            dict(
                                sandbox_id=sb_id,
                                session_id=sb.get("session_id", ""),
                                status=cur_status,
                                durable=bool(sb.get("durable", False)),
                            )
                        )
                page_rows = rows[offset : offset + limit]
                return self._send_json(
                    200,
                    dict(
                        sandboxes=page_rows,
                        pagination=dict(
                            limit=limit,
                            offset=offset,
                            total=len(rows),
                            has_more=(offset + len(page_rows)) < len(rows),
                        ),
                    ),
                )

            parts = [p for p in path.split("/") if p]
            # /api/v1/sandbox/:id ...
            if len(parts) >= 4 and parts[:3] == ["api", "v1", "sandbox"]:
                sb_id = parts[3]
                if len(parts) == 4:
                    with state.lock:
                        sb = state.sandboxes.get(sb_id)
                    if not sb:
                        return self._send_error(404, "SANDBOX_NOT_FOUND", "Not found")
                    return self._send_json(
                        200,
                        dict(
                            sandbox_id=sb_id,
                            session_id=sb.get("session_id", ""),
                            status="stopped" if sb["stopped"] else sb["status"],
                        ),
                    )
                if len(parts) == 6 and parts[4:6] == ["files", "download"]:
                    rel = (qs.get("path") or [""])[0]
                    if not rel.startswith("/workspace/"):
                        return self._send_error(
                            400, "VALIDATION_ERROR", "Path must be inside /workspace"
                        )
                    with state.lock:
                        sb = state.sandboxes.get(sb_id)
                    if not sb:
                        return self._send_error(404, "SANDBOX_NOT_FOUND", "Not found")
                    target = Path(sb["workspace"]) / rel[len("/workspace/") :]
                    if not target.is_file():
                        return self._send_error(
                            404, "FILE_NOT_FOUND", "Missing file: " + rel
                        )
                    data = target.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if len(parts) == 6 and parts[4] == "processes":
                    proc_id = parts[5]
                    with state.lock:
                        proc = state.processes.get((sb_id, proc_id))
                    if not proc:
                        return self._send_error(
                            404, "PROCESS_NOT_FOUND", "Process not found"
                        )
                    return self._send_json(
                        200,
                        dict(
                            process_id=proc_id,
                            status=proc["status"],
                            exit_code=proc["exit_code"],
                        ),
                    )
                if len(parts) == 7 and parts[4] == "processes" and parts[6] == "logs":
                    proc_id = parts[5]
                    stream = (qs.get("stream") or ["stdout"])[0]
                    offset = int((qs.get("offset") or ["0"])[0])
                    limit = int((qs.get("limit") or ["65536"])[0])
                    with state.lock:
                        proc = state.processes.get((sb_id, proc_id))
                        if not proc:
                            return self._send_error(
                                404, "PROCESS_NOT_FOUND", "Process not found"
                            )
                        buf = proc["stderr"] if stream == "stderr" else proc["stdout"]
                        chunk = buf[offset : offset + limit]
                        done = proc["status"] != "running" and (
                            offset + len(chunk)
                        ) >= len(buf)
                    return self._send_json(
                        200,
                        dict(
                            process_id=proc_id,
                            stream=stream,
                            offset=offset,
                            next_offset=offset + len(chunk),
                            end_offset=len(buf),
                            eof=done,
                            data=base64.b64encode(chunk).decode("ascii"),
                            status=proc["status"],
                        ),
                    )
                if len(parts) == 7 and parts[4] == "processes" and parts[6] == "result":
                    proc_id = parts[5]
                    with state.lock:
                        proc = state.processes.get((sb_id, proc_id))
                        if not proc:
                            return self._send_error(
                                404, "PROCESS_NOT_FOUND", "Process not found"
                            )
                        outcome = (
                            "pending"
                            if proc["status"] == "running"
                            else (
                                "succeeded"
                                if proc["exit_code"] == 0
                                else (
                                    "cancelled"
                                    if proc["status"] == "killed"
                                    else "failed"
                                )
                            )
                        )
                        payload = dict(
                            sandbox_id=sb_id,
                            process_id=proc_id,
                            status=proc["status"],
                            exit_code=proc["exit_code"],
                            outcome=outcome,
                            complete=proc["status"] != "running",
                            stdout=dict(
                                data=base64.b64encode(proc["stdout"]).decode("ascii"),
                                eof=True,
                            ),
                            stderr=dict(
                                data=base64.b64encode(proc["stderr"]).decode("ascii"),
                                eof=True,
                            ),
                        )
                    return self._send_json(200, payload)

            # /api/v1/swarms/presets and /api/v1/swarms/:id ...
            if path == "/api/v1/swarms/presets":
                return self._send_json(
                    200,
                    dict(
                        presets=[
                            dict(
                                id="feature-ship",
                                name="Feature Ship Swarm",
                                description="Design + test spec -> implement -> verify",
                                category="engineering",
                                default_concurrency=2,
                                default_egress_profile="package-registries",
                                workers=[
                                    dict(
                                        id="design",
                                        role="feature-designer",
                                        depends_on=[],
                                    ),
                                    dict(
                                        id="implement",
                                        role="feature-implementer",
                                        depends_on=["design"],
                                    ),
                                ],
                                waves=[["design"], ["implement"]],
                            )
                        ],
                        count=1,
                        egress_profiles={
                            "none": "No egress",
                            "package-registries": "Registries only",
                        },
                    ),
                )
            if len(parts) >= 4 and parts[:3] == ["api", "v1", "swarms"]:
                sw_id = parts[3]
                with state.lock:
                    sw = state.managed_swarms.get(sw_id)
                if not sw:
                    return self._send_error(
                        404, "AGENT_TASK_NOT_FOUND", "Swarm not found"
                    )
                if len(parts) == 4:
                    return self._send_json(
                        200,
                        dict(
                            id=sw_id,
                            status=sw["status"],
                            workers=sw["workers"],
                            sandbox_pool=sw.get("sandbox_pool"),
                            error=sw.get("error"),
                            synthesis_summary="Mock coding swarm completed cleanly.",
                            budget=sw.get(
                                "budget",
                                dict(
                                    max_usd=(sw.get("request") or {})
                                    .get("budget", {})
                                    .get("max_usd", 5.0),
                                    spent_usd=0.05,
                                    spent_tokens=1200,
                                ),
                            ),
                        ),
                    )
                if len(parts) == 5 and parts[4] == "patches":
                    return self._send_json(
                        200, dict(swarm_id=sw_id, patches=sw["patches"], conflicts=[])
                    )
                if len(parts) == 5 and parts[4] == "report":
                    return self._send_json(
                        200,
                        dict(
                            report=dict(swarm_id=sw_id, status=sw["status"]),
                            markdown="# Swarm Report\n",
                        ),
                    )
                if len(parts) == 7 and parts[4] == "workers" and parts[6] == "logs":
                    wid = parts[5]
                    wrec = sw["workers"].get(wid) or {}
                    return self._send_json(
                        200,
                        dict(
                            swarm_id=sw_id,
                            worker_id=wid,
                            status=wrec.get("status", "completed"),
                            sandbox_id=wrec.get("sandbox_id"),
                            exit_code=wrec.get("exit_code"),
                            output=wrec.get("output", ""),
                            error=wrec.get("error"),
                            live=False,
                            truncated=False,
                        ),
                    )

            return self._send_error(404, "NOT_FOUND", "Unknown GET route: " + path)

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            with state.lock:
                state.requests.append(("POST", path))
            if not self._auth_ok():
                return
            body = self._read_json()
            parts = [p for p in path.split("/") if p]

            if path == "/api/v1/sandbox/create":
                return self._send_json(201, state.create_sandbox(body))

            if len(parts) >= 4 and parts[:3] == ["api", "v1", "sandbox"]:
                sb_id = parts[3]
                if len(parts) == 5 and parts[4] == "stop":
                    with state.lock:
                        sb = state.sandboxes.get(sb_id)
                        if sb:
                            sb["stopped"] = True
                            sb["status"] = "stopped"
                    return self._send_json(
                        200, dict(sandbox_id=sb_id, status="stopped")
                    )
                if len(parts) == 5 and parts[4] == "files":
                    with state.lock:
                        sb = state.sandboxes.get(sb_id)
                    if not sb:
                        return self._send_error(404, "SANDBOX_NOT_FOUND", "Not found")
                    for entry in body.get("files") or []:
                        rpath = entry["path"]
                        if not rpath.startswith("/workspace/"):
                            return self._send_error(400, "VALIDATION_ERROR", "Bad path")
                        dest = Path(sb["workspace"]) / rpath[len("/workspace/") :]
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(base64.b64decode(entry["content"]))
                    return self._send_json(
                        200,
                        dict(success=True, files_written=len(body.get("files") or [])),
                    )
                if len(parts) == 5 and parts[4] == "execute":
                    cmd = body.get("command")
                    if isinstance(cmd, str) and any(
                        c in cmd for c in ("\n", "\r", "\t")
                    ):
                        return self._send_error(
                            400, "VALIDATION_ERROR", "Command contains newline/tab"
                        )
                    if isinstance(cmd, list) and any(
                        any(c in a for c in ("\n", "\r", "\t")) for a in cmd
                    ):
                        return self._send_error(
                            400, "VALIDATION_ERROR", "Command arg contains newline/tab"
                        )
                    res, err = state.run_in_workspace(sb_id, cmd, body.get("env"))
                    if err:
                        return self._send_error(*err)
                    return self._send_json(200, res)
                if len(parts) == 5 and parts[4] == "processes":
                    cmd = body.get("command")
                    if isinstance(cmd, list) and any(
                        any(c in str(a) for c in ("\n", "\r", "\t")) for a in cmd
                    ):
                        return self._send_error(
                            400,
                            "VALIDATION_ERROR",
                            "Command argument must not contain control characters",
                        )
                    res, err = state.start_process(sb_id, body)
                    if err:
                        return self._send_error(*err)
                    return self._send_json(201, res)
                if len(parts) == 5 and parts[4] == "snapshots":
                    res, err = state.create_snapshot(sb_id, body)
                    if err:
                        return self._send_error(*err)
                    return self._send_json(201, res)
                if len(parts) == 5 and parts[4] == "fork":
                    res, err = state.fork_from_snapshot(sb_id, body)
                    if err:
                        return self._send_error(*err)
                    return self._send_json(201, res)

            # /api/v1/caches/repos ...
            if parts[:4] == ["api", "v1", "caches", "repos"]:
                if not state.enable_repo_caches:
                    return self._send_error(
                        400, "FEATURE_DISABLED", "Repo caches disabled"
                    )
                if len(parts) == 5 and parts[4] == "resolve":
                    with state.lock:
                        match = next(
                            (
                                c
                                for c in state.repo_caches.values()
                                if c["repo_url"] == body.get("repo_url")
                                and c["status"] == "ready"
                            ),
                            None,
                        )
                    if match:
                        return self._send_json(
                            200,
                            dict(
                                cache_hit=True,
                                cache_id=match["id"],
                                snapshot_id=match["snapshot_id"],
                            ),
                        )
                    return self._send_json(200, dict(cache_hit=False, cache_id=None))
                if len(parts) == 4:
                    cid = "rc_" + uuid.uuid4().hex[:10]
                    rec = dict(
                        id=cid,
                        repo_url=body["repo_url"],
                        branch=body.get("branch", "main"),
                        ecosystem=body.get("ecosystem", "rust"),
                        status="cold",
                        snapshot_id=None,
                        seed_dir=None,
                    )
                    with state.lock:
                        state.repo_caches[cid] = rec
                    return self._send_json(201, rec)
                if len(parts) == 6 and parts[5] == "warm":
                    cid = parts[4]
                    with state.lock:
                        rec = state.repo_caches.get(cid)
                        if not rec:
                            return self._send_error(404, "NOT_FOUND", "Cache not found")
                        rec["status"] = "ready"
                        rec["snapshot_id"] = "csnap_" + cid
                    return self._send_json(
                        200,
                        dict(
                            cache_id=cid,
                            status="ready",
                            snapshot_id=rec["snapshot_id"],
                            warm_duration_ms=42,
                        ),
                    )
                if len(parts) == 6 and parts[5] == "fork":
                    cid = parts[4]
                    count = int(body.get("count", 1))
                    with state.lock:
                        rec = state.repo_caches.get(cid)
                    if not rec or rec["status"] != "ready":
                        return self._send_error(
                            409, "CACHE_NOT_READY", "Cache not ready"
                        )
                    forks = []
                    for _ in range(count):
                        sb_id = str(uuid.uuid4())
                        ws = state._new_workspace(sb_id, from_dir=rec.get("seed_dir"))
                        (ws / "target").mkdir(parents=True, exist_ok=True)
                        (ws / "target" / "warm.stamp").write_text(
                            "repo-cache-warm", encoding="utf-8"
                        )
                        with state.lock:
                            state.sandboxes[sb_id] = dict(
                                sandbox_id=sb_id,
                                id=sb_id,
                                status="running",
                                durable=False,
                                env=dict(body.get("env") or {}),
                                workspace=str(ws),
                                stopped=False,
                            )
                        forks.append(dict(sandbox_id=sb_id, status="running"))
                    return self._send_json(
                        201,
                        dict(
                            cache_id=cid,
                            snapshot_id=rec["snapshot_id"],
                            forks=forks,
                            total_ms=12,
                        ),
                    )

            # /api/v1/swarms (Managed Coding & Fix Swarms)
            if path == "/api/v1/swarms":
                return self._send_json(201, state.create_managed_swarm(body))
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "swarms"]
                and parts[4] == "steer"
            ):
                sw_id = parts[3]
                with state.lock:
                    sw = state.managed_swarms.get(sw_id)
                    if not sw:
                        return self._send_error(
                            404, "AGENT_TASK_NOT_FOUND", "Not found"
                        )
                    sw["steering_notes"].append(body)
                return self._send_json(
                    200,
                    dict(
                        id=sw_id,
                        status=sw["status"],
                        steering_notes=sw["steering_notes"],
                    ),
                )
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "swarms"]
                and parts[4] == "approve"
            ):
                sw_id = parts[3]
                with state.lock:
                    sw = state.managed_swarms.get(sw_id)
                    if not sw:
                        return self._send_error(
                            404, "AGENT_TASK_NOT_FOUND", "Not found"
                        )
                    sw["approved"] = True
                    for w in sw["workers"].values():
                        w["status"] = "completed"
                        w["exit_code"] = 0
                    sw["status"] = "completed"
                return self._send_json(
                    200, dict(id=sw_id, status="completed", workers=sw["workers"])
                )
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "swarms"]
                and parts[4] == "create-pr"
            ):
                sw_id = parts[3]
                with state.lock:
                    sw = state.managed_swarms.get(sw_id)
                    if not sw:
                        return self._send_error(
                            404, "AGENT_TASK_NOT_FOUND", "Not found"
                        )
                return self._send_json(
                    201,
                    dict(
                        repo=body.get("repo") or "stateset/demo",
                        number=42,
                        branch=body.get("branch_name") or ("swarm/" + sw_id),
                        draft=bool(body.get("draft", True)),
                        url="https://github.com/stateset/demo/pull/42",
                    ),
                )
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "swarms"]
                and parts[4] == "cancel"
            ):
                sw_id = parts[3]
                with state.lock:
                    sw = state.managed_swarms.get(sw_id)
                    if not sw:
                        return self._send_error(
                            404, "AGENT_TASK_NOT_FOUND", "Not found"
                        )
                    sw["cancelled"] = True
                    sw["status"] = "cancelled"
                return self._send_json(
                    200, dict(id=sw_id, status="cancelled", workers=sw["workers"])
                )

            return self._send_error(404, "NOT_FOUND", "Unknown POST route: " + path)

        def do_DELETE(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            with state.lock:
                state.requests.append(("DELETE", path))
            if not self._auth_ok():
                return
            parts = [p for p in path.split("/") if p]
            if (
                len(parts) == 6
                and parts[:3] == ["api", "v1", "sandbox"]
                and parts[4] == "processes"
            ):
                sb_id, proc_id = parts[3], parts[5]
                with state.lock:
                    proc = state.processes.get((sb_id, proc_id))
                    if proc:
                        proc["killed"] = True
                        proc["status"] = "killed"
                        proc["exit_code"] = -15
                return self._send_json(200, dict(process_id=proc_id, status="killed"))
            return self._send_error(404, "NOT_FOUND", "Unknown DELETE route: " + path)

    return Handler


class MockSandboxServer:
    def __init__(
        self,
        expected_api_key="sk-mock-stateset",
        enable_snapshots=True,
        enable_repo_caches=True,
        cargo_handler=None,
    ):
        self.state = MockSandboxState(
            expected_api_key=expected_api_key,
            enable_snapshots=enable_snapshots,
            enable_repo_caches=enable_repo_caches,
            cargo_handler=cargo_handler,
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        host, port = self.httpd.server_address
        self.url = "http://{}:{}".format(host, port)
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.state.cleanup()

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
