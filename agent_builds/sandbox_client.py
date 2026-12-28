"""Zero-dependency Python 3.8+ HTTP client for the StateSet Sandbox v1 API.

Explicit network operations only. Mutations carry Idempotency-Key headers and
mark ambiguous transport/5xx outcomes as ``outcome_unknown=True`` so callers
never automatically retry work whose remote side effect is uncertain.
"""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import time
from typing import Any, Dict
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import __version__

DEFAULT_BASE_URL = "https://api.sandbox.stateset.app"
DEFAULT_REQUEST_TIMEOUT = 30.0
DEFAULT_UPLOAD_CHUNK_BYTES = (
    3 * 1024 * 1024
)  # 3 MiB raw (~4 MiB base64, well below 10 MiB limit)
DEFAULT_MAX_DOWNLOAD_BYTES = 256 * 1024 * 1024
DEFINITE_REJECTION_STATUSES = frozenset(
    (400, 401, 402, 403, 404, 405, 409, 413, 415, 422, 429, 501)
)
LOOPBACK_HOSTS = frozenset(("127.0.0.1", "localhost", "::1"))
WORKSPACE_PREFIX = "/workspace"
VALID_SANDBOX_TERMINAL = frozenset(
    ("terminated", "terminating", "error", "recovery_failed", "stopped")
)


class SandboxApiError(RuntimeError):
    """Structured error from the StateSet Sandbox API or HTTP transport."""

    def __init__(
        self,
        message,
        status=None,
        code="SANDBOX_API_ERROR",
        details=None,
        request_id=None,
        outcome_unknown=False,
        retry_after=None,
    ):
        super().__init__(message)
        self.message = str(message)
        self.status = status
        self.code = str(code or "SANDBOX_API_ERROR")
        self.details = dict(details) if isinstance(details, dict) else {}
        self.request_id = request_id
        self.outcome_unknown = bool(outcome_unknown)
        self.retry_after = retry_after

    def to_dict(self):
        data = dict(
            code=self.code,
            message=self.message,
            outcome_unknown=self.outcome_unknown,
        )
        if self.status is not None:
            data["status"] = self.status
        if self.request_id:
            data["request_id"] = self.request_id
        if self.retry_after is not None:
            data["retry_after"] = self.retry_after
        if self.details:
            data["details"] = self.details
        return data


def _stateset_cli_config_paths():
    """Return candidate read-only paths for the StateSet Sandbox CLI config."""
    paths = []
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        paths.append(Path(xdg).expanduser() / "stateset-sandbox-nodejs" / "config.json")
    else:
        paths.append(
            Path.home() / ".config" / "stateset-sandbox-nodejs" / "config.json"
        )
    if sys.platform == "darwin":
        paths.append(
            Path.home()
            / "Library"
            / "Preferences"
            / "stateset-sandbox-nodejs"
            / "config.json"
        )
    return paths


def _load_stateset_cli_profile():
    """Read-only fallback to the StateSet Sandbox CLI profile config.

    Mirrors ``stateset-sandbox/cli/src/config.ts`` (``conf`` store) without
    ever creating or mutating files. Returns ``{}`` when absent or unreadable.
    """
    for path in _stateset_cli_config_paths():
        try:
            if not path.is_file():
                continue
            with path.open("rb") as handle:
                raw = handle.read(65536)
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        profiles = data.get("profiles")
        if isinstance(profiles, dict):
            profile_name = (
                os.environ.get("STATESET_PROFILE", "").strip()
                or str(data.get("activeProfile") or "default").strip()
                or "default"
            )
            chosen = profiles.get(profile_name)
            if isinstance(chosen, dict):
                return chosen
            return {}
        return data
    return {}


def normalize_base_url(raw_url=None):
    """Validate and normalize the controller origin URL (https, or loopback http)."""
    env_url = (
        os.environ.get("STATESET_BASE_URL") or os.environ.get("STATESET_API_URL") or ""
    ).strip()
    cli_url = ""
    if not raw_url and not env_url:
        cli_profile = _load_stateset_cli_profile()
        if isinstance(cli_profile.get("apiUrl"), str):
            cli_url = cli_profile["apiUrl"].strip()
    value = (raw_url or env_url or cli_url or DEFAULT_BASE_URL).strip()
    if not value:
        value = DEFAULT_BASE_URL
    parsed = urllib.parse.urlparse(value)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("https", "http") or not host:
        raise ValueError(
            "STATESET_BASE_URL must be a valid https:// URL (or loopback http:// for local testing)"
        )
    if scheme == "http" and host not in LOOPBACK_HOSTS:
        raise ValueError(
            "Refusing plaintext http:// STATESET_BASE_URL for non-loopback host: "
            + host
        )
    path = (parsed.path or "").rstrip("/")
    for suffix in ("/api/v1", "/api"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    netloc = parsed.netloc
    return "{}://{}{}".format(scheme, netloc, path)


def resolve_config(base_url=None, api_key=None, org_id=None, timeout=None):
    """Resolve explicit StateSet Sandbox connection settings from args, env, or CLI profile."""
    origin = normalize_base_url(base_url)
    if api_key is not None:
        key = str(api_key).strip()
    elif "STATESET_API_KEY" in os.environ:
        key = str(os.environ.get("STATESET_API_KEY") or "").strip()
    else:
        cli_profile = _load_stateset_cli_profile()
        raw_cli_key = cli_profile.get("apiKey")
        key = raw_cli_key.strip() if isinstance(raw_cli_key, str) else ""
    org = org_id if org_id is not None else os.environ.get("STATESET_ORG_ID", "")
    org = str(org).strip() or None
    if timeout is None:
        raw_timeout = os.environ.get("STATESET_SANDBOX_TIMEOUT", "")
        timeout = float(raw_timeout) if raw_timeout.strip() else DEFAULT_REQUEST_TIMEOUT
    if timeout <= 0:
        raise ValueError("Request timeout must be positive")
    return dict(base_url=origin, api_key=key, org_id=org, timeout=float(timeout))


def validate_workspace_path(path):
    """Validate an absolute path inside /workspace without traversal or controls."""
    if not isinstance(path, str) or not path or len(path) > 4096:
        raise ValueError("Sandbox path must be a bounded nonempty string")
    if any(ch in path for ch in ("\0", "\r", "\n", "\t")):
        raise ValueError("Sandbox path must not contain control characters")
    normalized = re.sub(r"/+", "/", path)
    if normalized != WORKSPACE_PREFIX and not normalized.startswith(
        WORKSPACE_PREFIX + "/"
    ):
        raise ValueError("Sandbox path must be inside /workspace: " + path)
    parts = normalized.split("/")
    if ".." in parts:
        raise ValueError("Sandbox path must not contain ..: " + path)
    return normalized


def encode_shell_script(script):
    """Encode a possibly multi-line bash script into a single-line argv list.

    The StateSet Sandbox API rejects newline/tab characters in command args, so
    base64-wrapping keeps multi-line scripts deterministic and injection-free.
    """
    if not isinstance(script, str) or not script:
        raise ValueError("Shell script must be a nonempty string")
    encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return ["bash", "-lc", "printf %s {} | base64 -d | bash".format(encoded)]


def _parse_retry_after(headers):
    if not headers:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    try:
        value = float(str(raw).strip())
        return value if value >= 0 else None
    except ValueError:
        return None


def _parse_error_body(raw_bytes):
    if not raw_bytes:
        return None, None, {}
    try:
        parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError:
        text = raw_bytes.decode("utf-8", errors="replace").strip()
        return None, text[:500] if text else None, {}
    if not isinstance(parsed, dict):
        return None, str(parsed)[:500], {}
    err = parsed.get("error")
    if isinstance(err, dict):
        return (
            err.get("code"),
            err.get("message"),
            err.get("details") if isinstance(err.get("details"), dict) else {},
        )
    return (
        parsed.get("code"),
        parsed.get("message") or (err if isinstance(err, str) else None),
        parsed.get("details") if isinstance(parsed.get("details"), dict) else {},
    )


def _is_unknown_outcome(method, status, details):
    if method.upper() in ("GET", "HEAD"):
        return False
    if isinstance(details, dict):
        if (
            details.get("outcome") == "unknown"
            or details.get("may_have_executed") is True
        ):
            return True
    if status is None:
        return True
    if status in DEFINITE_REJECTION_STATUSES:
        return False
    return status >= 500 or status == 408


class SandboxClient:
    """HTTP client for StateSet Sandbox v1 control plane and execd routes."""

    def __init__(
        self, base_url=None, api_key=None, org_id=None, timeout=None, ssl_context=None
    ):
        cfg = resolve_config(
            base_url=base_url, api_key=api_key, org_id=org_id, timeout=timeout
        )
        self.base_url = cfg["base_url"]
        self.api_key = cfg["api_key"]
        self.org_id = cfg["org_id"]
        self.timeout = cfg["timeout"]
        self.ssl_context = ssl_context

    def _require_key(self):
        if not self.api_key:
            raise SandboxApiError(
                "STATESET_API_KEY is not set. Export STATESET_API_KEY (from https://sandbox.stateset.app/dashboard/api-keys) before dispatching cloud swarm builds.",
                status=401,
                code="AUTH_REQUIRED",
                outcome_unknown=False,
            )

    def _headers(self, authenticated=True, idempotency_key=None, content_type=None):
        headers = {
            "Accept": "application/json",
            "User-Agent": "buildr-swarm/" + __version__,
        }
        if authenticated:
            self._require_key()
            headers["Authorization"] = "ApiKey " + self.api_key
        if self.org_id:
            headers["x-org-id"] = self.org_id
        if idempotency_key:
            headers["Idempotency-Key"] = str(idempotency_key)
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _url(self, path, query=None, versioned=True):
        prefix = "/api/v1" if versioned else ""
        url = self.base_url + prefix + path
        if query:
            filtered = {k: str(v) for k, v in query.items() if v is not None}
            if filtered:
                url += "?" + urllib.parse.urlencode(filtered)
        return url

    def request_json(
        self,
        method,
        path,
        body=None,
        query=None,
        authenticated=True,
        idempotency_key=None,
        timeout=None,
        versioned=True,
    ):
        url = self._url(path, query=query, versioned=versioned)
        data = None
        content_type = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=True, allow_nan=False).encode("utf-8")
            content_type = "application/json"
        headers = self._headers(
            authenticated=authenticated,
            idempotency_key=idempotency_key,
            content_type=content_type,
        )
        req = urllib.request.Request(
            url, data=data, headers=headers, method=method.upper()
        )
        effective_timeout = self.timeout if timeout is None else float(timeout)
        try:
            ctx = (
                self.ssl_context
                if (self.ssl_context is not None and url.startswith("https://"))
                else None
            )
            with urllib.request.urlopen(
                req, timeout=effective_timeout, context=ctx
            ) as resp:
                raw = resp.read()
                if not raw:
                    return {}
                try:
                    return json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise SandboxApiError(
                        "Invalid JSON response from StateSet Sandbox API ({} {}): {}".format(
                            method, path, exc
                        ),
                        status=getattr(resp, "status", None),
                        code="INVALID_RESPONSE",
                        request_id=resp.headers.get("x-request-id")
                        if resp.headers
                        else None,
                        outcome_unknown=method.upper() not in ("GET", "HEAD"),
                    )
        except urllib.error.HTTPError as err:
            raw = b""
            try:
                raw = err.read()
            except OSError:
                pass
            code, message, details = _parse_error_body(raw)
            request_id = err.headers.get("x-request-id") if err.headers else None
            retry_after = _parse_retry_after(err.headers)
            unknown = _is_unknown_outcome(method, err.code, details)
            raise SandboxApiError(
                message or "HTTP {} from {} {}".format(err.code, method, path),
                status=err.code,
                code=code or "HTTP_{}".format(err.code),
                details=details,
                request_id=request_id,
                outcome_unknown=unknown,
                retry_after=retry_after,
            )
        except (
            urllib.error.URLError,
            socket.timeout,
            TimeoutError,
            ssl.SSLError,
            OSError,
        ) as err:
            reason = getattr(err, "reason", err)
            raise SandboxApiError(
                "Transport error during {} {}: {}".format(method, path, reason),
                status=None,
                code="NETWORK_ERROR",
                outcome_unknown=method.upper() not in ("GET", "HEAD"),
            )

    def request_bytes(
        self,
        method,
        path,
        query=None,
        authenticated=True,
        timeout=None,
        max_bytes=DEFAULT_MAX_DOWNLOAD_BYTES,
    ):
        url = self._url(path, query=query, versioned=True)
        headers = self._headers(authenticated=authenticated)
        headers["Accept"] = "application/octet-stream, */*"
        req = urllib.request.Request(url, headers=headers, method=method.upper())
        effective_timeout = self.timeout if timeout is None else float(timeout)
        try:
            ctx = (
                self.ssl_context
                if (self.ssl_context is not None and url.startswith("https://"))
                else None
            )
            with urllib.request.urlopen(
                req, timeout=effective_timeout, context=ctx
            ) as resp:
                chunks = []
                total = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise SandboxApiError(
                            "Downloaded file exceeds max_bytes limit ({})".format(
                                max_bytes
                            ),
                            status=getattr(resp, "status", 200),
                            code="DOWNLOAD_TOO_LARGE",
                            outcome_unknown=False,
                        )
                    chunks.append(chunk)
                return b"".join(chunks)
        except urllib.error.HTTPError as err:
            raw = b""
            try:
                raw = err.read()
            except OSError:
                pass
            code, message, details = _parse_error_body(raw)
            request_id = err.headers.get("x-request-id") if err.headers else None
            raise SandboxApiError(
                message or "HTTP {} from {} {}".format(err.code, method, path),
                status=err.code,
                code=code or "HTTP_{}".format(err.code),
                details=details,
                request_id=request_id,
                outcome_unknown=False,
                retry_after=_parse_retry_after(err.headers),
            )
        except (
            urllib.error.URLError,
            socket.timeout,
            TimeoutError,
            ssl.SSLError,
            OSError,
        ) as err:
            reason = getattr(err, "reason", err)
            raise SandboxApiError(
                "Transport error during {} {}: {}".format(method, path, reason),
                status=None,
                code="NETWORK_ERROR",
                outcome_unknown=False,
            )

    # ------------------------------------------------------------------
    # Health & Templates
    # ------------------------------------------------------------------

    def health(self):
        return self.request_json(
            "GET", "/health", authenticated=False, versioned=False, timeout=10.0
        )

    def list_templates(self, category=None, search=None):
        return self.request_json(
            "GET", "/templates", query=dict(category=category, search=search)
        )

    def get_template(self, template_id):
        return self.request_json(
            "GET", "/templates/" + urllib.parse.quote(str(template_id), safe="")
        )

    def pool_overview(self, timeout=10.0):
        return self.request_json("GET", "/pool/overview", timeout=float(timeout))

    # ------------------------------------------------------------------
    # Sandboxes
    # ------------------------------------------------------------------

    def create_sandbox(self, options=None, idempotency_key=None):
        body = dict(options or {})
        key = idempotency_key or ("buildr-sb-" + uuid.uuid4().hex)
        return self.request_json(
            "POST",
            "/sandbox/create",
            body=body,
            idempotency_key=key,
            timeout=max(self.timeout, 240.0),
        )

    def create_from_template(self, template_id, options=None, idempotency_key=None):
        body = dict(options or {})
        body["template_id"] = template_id
        key = idempotency_key or ("buildr-tpl-" + uuid.uuid4().hex)
        return self.request_json(
            "POST",
            "/sandbox/create-from-template",
            body=body,
            idempotency_key=key,
            timeout=max(self.timeout, 240.0),
        )

    def get_sandbox(self, sandbox_id):
        return self.request_json(
            "GET", "/sandbox/" + urllib.parse.quote(str(sandbox_id), safe="")
        )

    def list_sandboxes(self, limit=100, offset=0, state=None):
        query: Dict[str, Any] = dict(
            limit=max(1, min(100, int(limit))),
            offset=max(0, int(offset)),
        )
        if state:
            if isinstance(state, (list, tuple, set)):
                query["state"] = ",".join(str(s) for s in state if s)
            else:
                query["state"] = str(state)
        return self.request_json("GET", "/sandboxes", query=query)

    def list_sandboxes_by_session(self, session_id, active_only=True, max_pages=5):
        target = str(session_id or "").strip()
        if not target:
            return []
        matches = []
        limit = 100
        for page in range(max(1, int(max_pages))):
            resp = self.list_sandboxes(limit=limit, offset=page * limit)
            entries = resp.get("sandboxes") or []
            if not isinstance(entries, list):
                break
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("session_id") or "") != target:
                    continue
                status = str(entry.get("status") or "").lower()
                if active_only and status in VALID_SANDBOX_TERMINAL:
                    continue
                matches.append(entry)
            pagination = resp.get("pagination")
            if isinstance(pagination, dict) and not pagination.get("has_more"):
                break
            if len(entries) < limit:
                break
        return matches

    def wait_for_sandbox(
        self,
        sandbox_id,
        target="running",
        timeout_seconds=180.0,
        poll_interval=2.0,
        cancel_check=None,
    ):
        deadline = time.monotonic() + float(timeout_seconds)
        consecutive_errors = 0
        while True:
            if cancel_check and cancel_check():
                raise SandboxApiError(
                    "Cancelled while waiting for sandbox " + str(sandbox_id),
                    code="CANCELLED",
                    outcome_unknown=False,
                )
            try:
                info = self.get_sandbox(sandbox_id)
                consecutive_errors = 0
            except SandboxApiError as err:
                if (
                    err.status in (429, 502, 503, 504)
                    and consecutive_errors < 8
                    and time.monotonic() < deadline
                ):
                    consecutive_errors += 1
                    backoff = (
                        err.retry_after
                        if err.retry_after is not None and err.retry_after > 0
                        else min(
                            30.0,
                            max(poll_interval, 0.05)
                            * (2 ** min(consecutive_errors, 4)),
                        )
                    )
                    time.sleep(
                        min(
                            30.0,
                            max(0.05, backoff),
                            max(0.05, deadline - time.monotonic()),
                        )
                    )
                    continue
                raise
            status = str(info.get("status") or "").lower()
            if status == target:
                return info
            if status in VALID_SANDBOX_TERMINAL and status != target:
                raise SandboxApiError(
                    'Sandbox {} entered terminal status "{}" while waiting for "{}"'.format(
                        sandbox_id, status, target
                    ),
                    status=409,
                    code="SANDBOX_TERMINAL",
                    details=dict(sandbox_id=sandbox_id, status=status),
                    outcome_unknown=False,
                )
            if time.monotonic() >= deadline:
                raise SandboxApiError(
                    'Timed out waiting for sandbox {} to reach "{}" (last status: "{}")'.format(
                        sandbox_id, target, status
                    ),
                    code="WAIT_TIMEOUT",
                    details=dict(sandbox_id=sandbox_id, status=status),
                    outcome_unknown=True,
                )
            time.sleep(min(poll_interval, max(0.05, deadline - time.monotonic())))

    def stop_sandbox(self, sandbox_id):
        return self.request_json(
            "POST",
            "/sandbox/" + urllib.parse.quote(str(sandbox_id), safe="") + "/stop",
            body={},
        )

    def extend_sandbox(self, sandbox_id, additional_seconds):
        return self.request_json(
            "POST",
            "/sandbox/" + urllib.parse.quote(str(sandbox_id), safe="") + "/extend",
            body=dict(additional_seconds=int(additional_seconds)),
        )

    # ------------------------------------------------------------------
    # Files (including safe chunked binary uploads & downloads)
    # ------------------------------------------------------------------

    def write_files(self, sandbox_id, files):
        validated = []
        for entry in files:
            path = validate_workspace_path(entry["path"])
            content = entry["content"]
            if isinstance(content, (bytes, bytearray)):
                content = base64.b64encode(bytes(content)).decode("ascii")
            validated.append(dict(path=path, content=content))
        return self.request_json(
            "POST",
            "/sandbox/" + urllib.parse.quote(str(sandbox_id), safe="") + "/files",
            body=dict(files=validated),
            timeout=max(self.timeout, 120.0),
        )

    def read_file(self, sandbox_id, path):
        clean = validate_workspace_path(path)
        return self.request_json(
            "GET",
            "/sandbox/" + urllib.parse.quote(str(sandbox_id), safe="") + "/files",
            query=dict(path=clean),
        )

    def download_file(self, sandbox_id, path, max_bytes=DEFAULT_MAX_DOWNLOAD_BYTES):
        clean = validate_workspace_path(path)
        return self.request_bytes(
            "GET",
            "/sandbox/"
            + urllib.parse.quote(str(sandbox_id), safe="")
            + "/files/download",
            query=dict(path=clean),
            timeout=max(self.timeout, 120.0),
            max_bytes=max_bytes,
        )

    def upload_bytes(
        self, sandbox_id, remote_path, data, chunk_bytes=DEFAULT_UPLOAD_CHUNK_BYTES
    ):
        """Upload arbitrary binary data to /workspace/... cleanly under API size limits."""
        clean = validate_workspace_path(remote_path)
        raw = bytes(data)
        if len(raw) <= chunk_bytes:
            self.write_files(sandbox_id, [dict(path=clean, content=raw)])
            return dict(
                path=clean,
                bytes=len(raw),
                chunks=1,
                sha256=hashlib.sha256(raw).hexdigest(),
            )

        upload_id = uuid.uuid4().hex[:12]
        stage_dir = "/workspace/.buildr-sync/" + upload_id
        part_paths = []
        offset = 0
        index = 0
        while offset < len(raw):
            chunk = raw[offset : offset + chunk_bytes]
            part_path = "{}/part-{:04d}".format(stage_dir, index)
            self.write_files(sandbox_id, [dict(path=part_path, content=chunk)])
            part_paths.append(part_path)
            offset += len(chunk)
            index += 1

        digest = hashlib.sha256(raw).hexdigest()
        quoted_target = _sh_quote(clean)
        quoted_stage = _sh_quote(stage_dir)
        script = "\n".join(
            [
                "set -euo pipefail",
                'mkdir -p "$(dirname {})"'.format(quoted_target),
                "cat {} > {}".format(
                    " ".join(_sh_quote(p) for p in part_paths), quoted_target
                ),
                "rm -rf {}".format(quoted_stage),
                "actual=\"$(sha256sum {} | awk '{{print $1}}')\"".format(quoted_target),
                'if [ "$actual" != "{}" ]; then echo "upload sha256 mismatch: $actual" >&2; exit 1; fi'.format(
                    digest
                ),
            ]
        )
        res = self.execute(
            sandbox_id,
            encode_shell_script(script),
            working_dir="/workspace",
            timeout_ms=120000,
        )
        if res.get("exit_code", res.get("exitCode", 1)) != 0:
            raise SandboxApiError(
                "Failed to reassemble chunked upload at {}: {}".format(
                    clean, (res.get("stderr") or res.get("stdout") or "")[:500]
                ),
                code="UPLOAD_REASSEMBLY_FAILED",
                outcome_unknown=False,
            )
        return dict(path=clean, bytes=len(raw), chunks=len(part_paths), sha256=digest)

    # ------------------------------------------------------------------
    # Command Execution & Supervised Processes
    # ------------------------------------------------------------------

    def execute(
        self, sandbox_id, command, working_dir="/workspace", env=None, timeout_ms=300000
    ):
        body = dict(command=command, working_dir=validate_workspace_path(working_dir))
        if env:
            body["env"] = {str(k): str(v) for k, v in env.items()}
        if timeout_ms is not None:
            body["timeout"] = max(1000, min(600000, int(timeout_ms)))
        http_timeout = max(self.timeout, (body.get("timeout", 300000) / 1000.0) + 30.0)
        return self.request_json(
            "POST",
            "/sandbox/" + urllib.parse.quote(str(sandbox_id), safe="") + "/execute",
            body=body,
            timeout=http_timeout,
        )

    def start_process(
        self,
        sandbox_id,
        command,
        working_dir="/workspace",
        env=None,
        name=None,
        timeout_seconds=None,
        idempotency_key=None,
    ):
        body = dict(
            command=command,
            working_dir=validate_workspace_path(working_dir),
            restart="never",
            stdin=False,
        )
        if env:
            body["env"] = {str(k): str(v) for k, v in env.items()}
        if name:
            body["name"] = str(name)[:128]
        if timeout_seconds is not None:
            body["timeout_seconds"] = int(timeout_seconds)
        key = idempotency_key or ("buildr-proc-" + uuid.uuid4().hex)
        return self.request_json(
            "POST",
            "/sandbox/" + urllib.parse.quote(str(sandbox_id), safe="") + "/processes",
            body=body,
            idempotency_key=key,
        )

    def get_process(self, sandbox_id, process_id):
        return self.request_json(
            "GET",
            "/sandbox/{}/processes/{}".format(
                urllib.parse.quote(str(sandbox_id), safe=""),
                urllib.parse.quote(str(process_id), safe=""),
            ),
        )

    def get_process_result(self, sandbox_id, process_id, tail_bytes=65536):
        return self.request_json(
            "GET",
            "/sandbox/{}/processes/{}/result".format(
                urllib.parse.quote(str(sandbox_id), safe=""),
                urllib.parse.quote(str(process_id), safe=""),
            ),
            query=dict(tail_bytes=int(tail_bytes)),
        )

    def read_process_logs(
        self, sandbox_id, process_id, stream="stdout", offset=0, limit=65536
    ):
        return self.request_json(
            "GET",
            "/sandbox/{}/processes/{}/logs".format(
                urllib.parse.quote(str(sandbox_id), safe=""),
                urllib.parse.quote(str(process_id), safe=""),
            ),
            query=dict(stream=stream, offset=int(offset), limit=int(limit)),
        )

    def kill_process(self, sandbox_id, process_id, grace_seconds=5):
        return self.request_json(
            "DELETE",
            "/sandbox/{}/processes/{}".format(
                urllib.parse.quote(str(sandbox_id), safe=""),
                urllib.parse.quote(str(process_id), safe=""),
            ),
            query=dict(grace_seconds=int(grace_seconds)),
        )

    # ------------------------------------------------------------------
    # Durable CSI Snapshots & Forking
    # ------------------------------------------------------------------

    def create_snapshot(
        self,
        sandbox_id,
        name=None,
        description=None,
        wait=True,
        timeout_seconds=120,
        idempotency_key=None,
    ):
        body: Dict[str, Any] = dict(wait=bool(wait))
        if name:
            body["name"] = str(name)[:63]
        if description:
            body["description"] = str(description)[:500]
        if timeout_seconds is not None:
            body["timeout_seconds"] = max(1, min(120, int(timeout_seconds)))
        key = idempotency_key or ("buildr-snap-" + uuid.uuid4().hex)
        return self.request_json(
            "POST",
            "/sandbox/" + urllib.parse.quote(str(sandbox_id), safe="") + "/snapshots",
            body=body,
            idempotency_key=key,
            timeout=max(self.timeout, 180.0),
        )

    def get_snapshot(self, sandbox_id, snapshot_id):
        return self.request_json(
            "GET",
            "/sandbox/{}/snapshots/{}".format(
                urllib.parse.quote(str(sandbox_id), safe=""),
                urllib.parse.quote(str(snapshot_id), safe=""),
            ),
        )

    def fork_from_snapshot(
        self,
        sandbox_id,
        snapshot_id,
        cpus=None,
        memory=None,
        timeout_seconds=None,
        idempotency_key=None,
    ):
        body: Dict[str, Any] = dict(snapshot_id=str(snapshot_id))
        if cpus is not None:
            body["cpus"] = str(cpus)
        if memory is not None:
            body["memory"] = str(memory)
        if timeout_seconds is not None:
            body["timeout_seconds"] = int(timeout_seconds)
        key = idempotency_key or ("buildr-fork-" + uuid.uuid4().hex)
        return self.request_json(
            "POST",
            "/sandbox/" + urllib.parse.quote(str(sandbox_id), safe="") + "/fork",
            body=body,
            idempotency_key=key,
            timeout=max(self.timeout, 180.0),
        )

    def delete_snapshot(self, sandbox_id, snapshot_id):
        return self.request_json(
            "DELETE",
            "/sandbox/{}/snapshots/{}".format(
                urllib.parse.quote(str(sandbox_id), safe=""),
                urllib.parse.quote(str(snapshot_id), safe=""),
            ),
        )

    # ------------------------------------------------------------------
    # Per-Repo CoW Build Caches (/api/v1/caches/repos)
    # ------------------------------------------------------------------

    def list_repo_caches(self, repo_url=None, branch=None, ecosystem=None, status=None):
        return self.request_json(
            "GET",
            "/caches/repos",
            query=dict(
                repo_url=repo_url, branch=branch, ecosystem=ecosystem, status=status
            ),
        )

    def resolve_repo_cache(self, repo_url, branch=None, lockfile_hash=None):
        body = dict(repo_url=repo_url)
        if branch:
            body["branch"] = branch
        if lockfile_hash:
            body["lockfile_hash"] = lockfile_hash
        return self.request_json("POST", "/caches/repos/resolve", body=body)

    def create_repo_cache(
        self,
        repo_url,
        branch=None,
        ecosystem="rust",
        lockfile_hash=None,
        mount_paths=None,
        warm_command=None,
        restore_command=None,
        ttl_hours=168,
    ):
        body = dict(repo_url=repo_url, ecosystem=ecosystem, ttl_hours=int(ttl_hours))
        if branch:
            body["branch"] = branch
        if lockfile_hash:
            body["lockfile_hash"] = lockfile_hash
        if mount_paths:
            body["mount_paths"] = list(mount_paths)
        if warm_command:
            body["warm_command"] = warm_command
        if restore_command:
            body["restore_command"] = restore_command
        return self.request_json("POST", "/caches/repos", body=body)

    def warm_repo_cache(
        self,
        cache_id,
        git_ref=None,
        lockfile_hash=None,
        cpus=None,
        memory=None,
        image=None,
        workspace_size=None,
        timeout_seconds=None,
        env=None,
    ):
        body = {}
        for key, value in (
            ("git_ref", git_ref),
            ("lockfile_hash", lockfile_hash),
            ("cpus", cpus),
            ("memory", memory),
            ("image", image),
            ("workspace_size", workspace_size),
            ("timeout_seconds", timeout_seconds),
            ("env", env),
        ):
            if value is not None:
                body[key] = value
        return self.request_json(
            "POST",
            "/caches/repos/{}/warm".format(urllib.parse.quote(str(cache_id), safe="")),
            body=body,
            timeout=max(self.timeout, float(timeout_seconds or 600) + 60.0),
        )

    def fork_repo_cache(
        self,
        cache_id,
        count=1,
        cpus=None,
        memory=None,
        image=None,
        workspace_size=None,
        timeout_seconds=None,
        env=None,
        label_prefix=None,
    ):
        body = dict(count=int(count))
        for key, value in (
            ("cpus", cpus),
            ("memory", memory),
            ("image", image),
            ("workspace_size", workspace_size),
            ("timeout_seconds", timeout_seconds),
            ("env", env),
            ("label_prefix", label_prefix),
        ):
            if value is not None:
                body[key] = value
        return self.request_json(
            "POST",
            "/caches/repos/{}/fork".format(urllib.parse.quote(str(cache_id), safe="")),
            body=body,
            timeout=max(self.timeout, 120.0),
        )

    def delete_repo_cache(self, cache_id):
        return self.request_json(
            "DELETE",
            "/caches/repos/" + urllib.parse.quote(str(cache_id), safe=""),
        )

    # ------------------------------------------------------------------
    # Managed Cloud Swarms (/api/v1/swarms — Coding & Fix Swarms)
    # ------------------------------------------------------------------

    def list_swarm_presets(self):
        return self.request_json("GET", "/swarms/presets")

    def plan_managed_swarm(self, payload):
        return self.request_json("POST", "/swarms/plan", body=dict(payload))

    def list_managed_swarms(self, status=None, limit=25, source="managed"):
        query: Dict[str, Any] = dict(limit=max(1, min(100, int(limit))))
        if status:
            query["status"] = str(status)
        if source:
            query["source"] = str(source)
        return self.request_json("GET", "/swarms", query=query)

    def create_managed_swarm(self, payload, idempotency_key=None):
        key = idempotency_key or ("buildr-swarm-" + uuid.uuid4().hex)
        return self.request_json(
            "POST",
            "/swarms",
            body=dict(payload),
            idempotency_key=key,
            timeout=max(self.timeout, 60.0),
        )

    def get_managed_swarm(self, swarm_id):
        return self.request_json(
            "GET", "/swarms/" + urllib.parse.quote(str(swarm_id), safe="")
        )

    def steer_managed_swarm(self, swarm_id, message, worker_id=None):
        body: Dict[str, Any] = dict(message=str(message))
        if worker_id:
            body["worker_id"] = str(worker_id)
        return self.request_json(
            "POST",
            "/swarms/{}/steer".format(urllib.parse.quote(str(swarm_id), safe="")),
            body=body,
        )

    def approve_managed_swarm(self, swarm_id, steering_prompt=None):
        body: Dict[str, Any] = {}
        if steering_prompt:
            body["steering_prompt"] = str(steering_prompt)
        return self.request_json(
            "POST",
            "/swarms/{}/approve".format(urllib.parse.quote(str(swarm_id), safe="")),
            body=body,
        )

    def cancel_managed_swarm(self, swarm_id, stop_sandboxes=True):
        return self.request_json(
            "POST",
            "/swarms/{}/cancel".format(urllib.parse.quote(str(swarm_id), safe="")),
            body=dict(stop_sandboxes=bool(stop_sandboxes)),
        )

    def get_managed_swarm_patches(self, swarm_id):
        return self.request_json(
            "GET",
            "/swarms/{}/patches".format(urllib.parse.quote(str(swarm_id), safe="")),
        )

    def get_managed_swarm_report(self, swarm_id, fmt="json"):
        return self.request_json(
            "GET",
            "/swarms/{}/report".format(urllib.parse.quote(str(swarm_id), safe="")),
            query=dict(format=str(fmt)),
        )

    def get_managed_swarm_worker_logs(self, swarm_id, worker_id, limit_bytes=32768):
        return self.request_json(
            "GET",
            "/swarms/{}/workers/{}/logs".format(
                urllib.parse.quote(str(swarm_id), safe=""),
                urllib.parse.quote(str(worker_id), safe=""),
            ),
            query=dict(limit_bytes=int(limit_bytes))
            if limit_bytes is not None
            else None,
        )

    def create_managed_swarm_pr(self, swarm_id, options=None):
        body = dict(options or {})
        return self.request_json(
            "POST",
            "/swarms/{}/create-pr".format(urllib.parse.quote(str(swarm_id), safe="")),
            body=body,
            timeout=max(self.timeout, 60.0),
        )


def _sh_quote(value):
    return "'" + str(value).replace("'", "'\"'\"'") + "'"
