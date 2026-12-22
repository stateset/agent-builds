"""Isolated WAL SQLite store for cloud Rust build swarms.

Lives alongside queue.sqlite3 at ``<state-root>/swarms.sqlite3`` so the live
Buildr queue stays at SCHEMA_VERSION=2 with full mixed-version compatibility.
Read-only opens never create files, directories, or schema state.
"""

import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Optional
import uuid

from . import __version__
from .store import alive

SWARM_SCHEMA_VERSION = 1
SWARM_STATES = (
    "queued",
    "preparing",
    "running",
    "cancelling",
    "succeeded",
    "failed",
    "cancelled",
    "uncertain",
)
SWARM_TERMINAL = ("succeeded", "failed", "cancelled", "uncertain")
WORKER_STATES = (
    "pending",
    "provisioning",
    "syncing",
    "running",
    "succeeded",
    "failed",
    "cancelled",
    "skipped",
    "uncertain",
)
WORKER_TERMINAL = ("succeeded", "failed", "cancelled", "skipped", "uncertain")
SWARM_HANDLE_RE = re.compile(r"^[0-9a-f]{12}$")


def resolve_state_root(root=None):
    return (
        Path(
            root
            or os.environ.get("AGENT_BUILDS_STATE")
            or (Path.home() / ".local/state/agent-builds")
        )
        .expanduser()
        .resolve()
    )


def validate_handle(handle):
    if not isinstance(handle, str) or not SWARM_HANDLE_RE.fullmatch(handle):
        raise ValueError("Invalid swarm handle: " + str(handle))
    return handle


class SwarmStore:
    """Persistent, serialized store for cloud Rust build swarms and caches."""

    def __init__(self, root=None, read_only=False):
        self.root = resolve_state_root(root)
        self.path = self.root / "swarms.sqlite3"
        self.read_only = bool(read_only)
        self._lock = threading.RLock()
        self.db: Optional[sqlite3.Connection] = None
        if self.read_only:
            if self.path.exists():
                self.db = sqlite3.connect(
                    self.path.as_uri() + "?mode=ro",
                    uri=True,
                    timeout=15,
                    isolation_level=None,
                    check_same_thread=False,
                )
                self.db.row_factory = sqlite3.Row
                self.db.execute("PRAGMA query_only=ON")
                self.db.execute("PRAGMA busy_timeout=5000")
            return
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(str(self.root), 0o700)
        (self.root / "swarms").mkdir(exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(
            str(self.path), timeout=15, isolation_level=None, check_same_thread=False
        )
        self.db.row_factory = sqlite3.Row
        os.chmod(str(self.path), 0o600)
        self.db.execute("PRAGMA busy_timeout=15000")
        try:
            self._ensure_schema()
        except BaseException:
            self.db.close()
            raise

    def _conn(self) -> sqlite3.Connection:
        if self.db is None:
            raise ValueError("SwarmStore database is not open")
        return self.db

    def _ensure_schema(self):
        db = self._conn()
        descriptor = os.open(
            str(self.root / "swarm-schema.lock"),
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(descriptor, "a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SWARM_SCHEMA_VERSION:
                raise ValueError(
                    "Swarm store schema is newer than this Buildr; use a current runner"
                )
            if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                db.execute("PRAGMA journal_mode=WAL")
            if version < 1:
                with self.transaction():
                    self._migrate_1()
                    db.execute("PRAGMA user_version=1")

    def _migrate_1(self):
        db = self._conn()
        db.execute("""CREATE TABLE IF NOT EXISTS swarms (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            mode TEXT NOT NULL,
            cwd TEXT NOT NULL,
            repo_url TEXT NOT NULL DEFAULT '',
            lockfile_hash TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL,
            created REAL NOT NULL,
            started REAL,
            finished REAL,
            reason TEXT NOT NULL DEFAULT '',
            owner_pid INTEGER,
            owner_start TEXT,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            definition TEXT NOT NULL DEFAULT '{}',
            cache_info TEXT NOT NULL DEFAULT '{}',
            managed_swarm_id TEXT NOT NULL DEFAULT '',
            parent_swarm_id TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '{}',
            accounting TEXT NOT NULL DEFAULT '{}',
            artifacts TEXT NOT NULL DEFAULT '[]',
            patches TEXT NOT NULL DEFAULT '[]',
            runner_version TEXT NOT NULL DEFAULT ''
        )""")
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_swarms_created ON swarms(created DESC)"
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_swarms_state ON swarms(state)")
        db.execute("""CREATE TABLE IF NOT EXISTS swarm_workers (
            swarm_id TEXT NOT NULL,
            worker_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            name TEXT NOT NULL,
            package TEXT NOT NULL DEFAULT '',
            packages TEXT NOT NULL DEFAULT '[]',
            command TEXT NOT NULL,
            depends_on TEXT NOT NULL DEFAULT '[]',
            wave INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'pending',
            sandbox_id TEXT NOT NULL DEFAULT '',
            process_id TEXT NOT NULL DEFAULT '',
            exit_code INTEGER,
            reason TEXT NOT NULL DEFAULT '',
            created REAL NOT NULL,
            started REAL,
            finished REAL,
            log_path TEXT NOT NULL DEFAULT '',
            stdout_offset INTEGER NOT NULL DEFAULT 0,
            stderr_offset INTEGER NOT NULL DEFAULT 0,
            diagnostics TEXT NOT NULL DEFAULT '{}',
            artifacts TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (swarm_id, worker_id)
        )""")
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_swarm_workers_swarm ON swarm_workers(swarm_id, ordinal)"
        )
        db.execute("""CREATE TABLE IF NOT EXISTS swarm_caches (
            repo_key TEXT NOT NULL,
            lockfile_hash TEXT NOT NULL,
            strategy TEXT NOT NULL,
            cwd TEXT NOT NULL DEFAULT '',
            repo_url TEXT NOT NULL DEFAULT '',
            cache_id TEXT NOT NULL DEFAULT '',
            seed_sandbox_id TEXT NOT NULL DEFAULT '',
            snapshot_id TEXT NOT NULL DEFAULT '',
            base_commit TEXT NOT NULL DEFAULT '',
            image TEXT NOT NULL DEFAULT '',
            created REAL NOT NULL,
            last_used REAL NOT NULL,
            hits INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ready',
            PRIMARY KEY (repo_key, lockfile_hash, strategy)
        )""")

    def close(self):
        with self._lock:
            if self.db is not None:
                self.db.close()
                self.db = None

    @contextlib.contextmanager
    def transaction(self):
        if self.read_only or self.db is None:
            raise ValueError("SwarmStore is open read-only")
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.execute("COMMIT")
            except BaseException:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    @contextlib.contextmanager
    def read_snapshot(self):
        if self.db is None:
            yield
            return
        with self._lock:
            self.db.execute("BEGIN DEFERRED")
            try:
                yield
            finally:
                try:
                    self.db.execute("COMMIT")
                except sqlite3.Error:
                    pass

    # ------------------------------------------------------------------
    # Private State Directories
    # ------------------------------------------------------------------

    def swarm_dir(self, swarm_id):
        validate_handle(swarm_id)
        return self.root / "swarms" / swarm_id

    def worker_log_path(self, swarm_id, worker_id):
        safe_worker = re.sub(r"[^A-Za-z0-9._-]", "_", str(worker_id))[:64] or "worker"
        return self.swarm_dir(swarm_id) / "logs" / (safe_worker + ".log")

    def controller_log_path(self, swarm_id):
        return self.swarm_dir(swarm_id) / "controller.log"

    def artifacts_dir(self, swarm_id):
        return self.swarm_dir(swarm_id) / "artifacts"

    def patches_dir(self, swarm_id):
        return self.swarm_dir(swarm_id) / "patches"

    def ensure_swarm_dirs(self, swarm_id):
        if self.read_only:
            raise ValueError("Cannot create swarm directories on a read-only store")
        base = self.swarm_dir(swarm_id)
        for sub in (base, base / "logs", base / "artifacts", base / "patches"):
            sub.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(str(sub), 0o700)
        return base

    # ------------------------------------------------------------------
    # Swarm & Worker CRUD
    # ------------------------------------------------------------------

    def create_swarm(
        self,
        name,
        mode,
        cwd,
        definition,
        workers,
        repo_url="",
        lockfile_hash="",
        source=None,
        parent_swarm_id="",
        accounting=None,
    ):
        handle = uuid.uuid4().hex[:12]
        now = time.time()
        self.ensure_swarm_dirs(handle)
        initial_accounting = dict(
            local_cpu_slots_reserved=0,
            local_memory_gb_reserved=0,
            cloud_workers=len(workers),
            cloud_vcpus_per_worker=definition.get("cpus", "4"),
            cloud_memory_per_worker=definition.get("memory", "8Gi"),
            sync_bytes=0,
            sync_mode="pending",
        )
        if accounting:
            initial_accounting.update(accounting)

        with self.transaction():
            db = self._conn()
            db.execute(
                """INSERT INTO swarms (
                    id, name, mode, cwd, repo_url, lockfile_hash, state, created,
                    definition, source, parent_swarm_id, accounting, runner_version
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    handle,
                    str(name)[:128],
                    str(mode),
                    str(cwd),
                    str(repo_url or ""),
                    str(lockfile_hash or ""),
                    "queued",
                    now,
                    json.dumps(definition, ensure_ascii=True),
                    json.dumps(source or {}, ensure_ascii=True),
                    str(parent_swarm_id or ""),
                    json.dumps(initial_accounting, ensure_ascii=True),
                    __version__,
                ),
            )
            for ordinal, worker in enumerate(workers):
                log_path = str(self.worker_log_path(handle, worker["id"]))
                db.execute(
                    """INSERT INTO swarm_workers (
                        swarm_id, worker_id, ordinal, name, package, packages, command,
                        depends_on, wave, state, created, log_path
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        handle,
                        worker["id"],
                        ordinal,
                        str(worker.get("name") or worker["id"])[:128],
                        str(worker.get("package") or ""),
                        json.dumps(
                            list(worker.get("packages") or []), ensure_ascii=True
                        ),
                        json.dumps(
                            list(worker.get("command") or []), ensure_ascii=True
                        ),
                        json.dumps(
                            list(worker.get("depends_on") or []), ensure_ascii=True
                        ),
                        int(worker.get("wave", 0)),
                        "pending",
                        now,
                        log_path,
                    ),
                )
        return handle

    def update_swarm(self, swarm_id, **fields):
        validate_handle(swarm_id)
        json_cols = {
            "definition",
            "cache_info",
            "source",
            "accounting",
            "artifacts",
            "patches",
        }
        allowed = {
            "state",
            "started",
            "finished",
            "reason",
            "owner_pid",
            "owner_start",
            "cancel_requested",
            "cache_info",
            "managed_swarm_id",
            "source",
            "accounting",
            "artifacts",
            "patches",
        }
        updates = {}
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError("Unsupported swarm field: " + key)
            updates[key] = (
                json.dumps(value, ensure_ascii=True) if key in json_cols else value
            )
        if not updates:
            return
        cols = ", ".join(k + "=?" for k in updates)
        params = list(updates.values()) + [swarm_id]
        with self.transaction():
            self._conn().execute("UPDATE swarms SET " + cols + " WHERE id=?", params)

    def update_worker(self, swarm_id, worker_id, **fields):
        validate_handle(swarm_id)
        json_cols = {"diagnostics", "artifacts"}
        allowed = {
            "state",
            "sandbox_id",
            "process_id",
            "exit_code",
            "reason",
            "started",
            "finished",
            "stdout_offset",
            "stderr_offset",
            "diagnostics",
            "artifacts",
        }
        updates = {}
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError("Unsupported swarm worker field: " + key)
            updates[key] = (
                json.dumps(value, ensure_ascii=True) if key in json_cols else value
            )
        if not updates:
            return
        cols = ", ".join(k + "=?" for k in updates)
        params = list(updates.values()) + [swarm_id, worker_id]
        with self.transaction():
            self._conn().execute(
                "UPDATE swarm_workers SET "
                + cols
                + " WHERE swarm_id=? AND worker_id=?",
                params,
            )

    def request_cancel(self, swarm_id):
        validate_handle(swarm_id)
        with self.transaction():
            db = self._conn()
            row = db.execute(
                "SELECT state FROM swarms WHERE id=?", (swarm_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Unknown swarm: " + swarm_id)
            if row["state"] in SWARM_TERMINAL:
                return False
            next_state = (
                "cancelling"
                if row["state"] in ("preparing", "running")
                else "cancelled"
            )
            finished = time.time() if next_state == "cancelled" else None
            db.execute(
                "UPDATE swarms SET cancel_requested=1, state=?, finished=COALESCE(finished, ?), reason=? WHERE id=?",
                (next_state, finished, "Cancellation requested", swarm_id),
            )
            if next_state == "cancelled":
                db.execute(
                    "UPDATE swarm_workers SET state='cancelled', finished=COALESCE(finished, ?), reason='Cancelled before start' WHERE swarm_id=? AND state='pending'",
                    (finished, swarm_id),
                )
            return True

    def is_cancel_requested(self, swarm_id):
        if self.db is None:
            return False
        with self._lock:
            row = self.db.execute(
                "SELECT cancel_requested FROM swarms WHERE id=?", (swarm_id,)
            ).fetchone()
            return bool(row and row["cancel_requested"])

    def raw_swarm(self, swarm_id):
        validate_handle(swarm_id)
        if self.db is None:
            raise ValueError("Unknown swarm: " + swarm_id)
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM swarms WHERE id=?", (swarm_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Unknown swarm: " + swarm_id)
            return dict(row)

    def _describe_worker(self, row):
        data = dict(row)
        data["packages"] = json.loads(data.get("packages") or "[]")
        data["command"] = json.loads(data.get("command") or "[]")
        data["depends_on"] = json.loads(data.get("depends_on") or "[]")
        data["diagnostics"] = json.loads(data.get("diagnostics") or "{}")
        data["artifacts"] = json.loads(data.get("artifacts") or "[]")
        end = data["finished"] or time.time()
        data["elapsed_seconds"] = (
            round(max(0.0, end - data["started"]), 2) if data["started"] else 0.0
        )
        return data

    def describe_swarm(self, row, worker_rows=None):
        data = dict(row)
        for col in (
            "definition",
            "cache_info",
            "source",
            "accounting",
            "artifacts",
            "patches",
        ):
            default = "[]" if col in ("artifacts", "patches") else "{}"
            data[col] = json.loads(data.get(col) or default)
        workers = [self._describe_worker(w) for w in (worker_rows or [])]
        counts = dict.fromkeys(WORKER_STATES, 0)
        for w in workers:
            if w["state"] in counts:
                counts[w["state"]] += 1
        now = data["finished"] or time.time()
        data["complete"] = data["state"] in SWARM_TERMINAL
        data["cancel_requested"] = bool(data.get("cancel_requested"))
        data["elapsed_seconds"] = round(max(0.0, now - data["created"]), 2)
        data["controller_alive"] = (
            alive(data.get("owner_pid"), data.get("owner_start"))
            if data.get("owner_pid")
            else False
        )
        data["controller_log_path"] = str(self.controller_log_path(data["id"]))
        data["worker_counts"] = counts
        data["worker_total"] = len(workers)
        data["workers"] = workers
        data["local_reservations"] = dict(
            cpu_slots=0,
            memory_gb=0,
            note="Cloud swarm builds execute in StateSet sandboxes and reserve zero local workstation CPU/RAM slots.",
        )
        return data

    def get_swarm(self, swarm_id):
        with self._lock:
            row = self.raw_swarm(swarm_id)
            workers = (
                self._conn()
                .execute(
                    "SELECT * FROM swarm_workers WHERE swarm_id=? ORDER BY ordinal ASC",
                    (swarm_id,),
                )
                .fetchall()
            )
            return self.describe_swarm(row, workers)

    def list_swarms(self, active=False, repo=None, limit=20):
        if self.db is None:
            return []
        limit = max(1, min(100, int(limit)))
        clauses = []
        params = []
        if active:
            clauses.append(
                "state NOT IN ('succeeded','failed','cancelled','uncertain')"
            )
        if repo:
            resolved = str(Path(repo).expanduser().resolve())
            clauses.append("cwd=?")
            params.append(resolved)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM swarms" + where + " ORDER BY created DESC LIMIT ?",
                params + [limit],
            ).fetchall()
            results = []
            for row in rows:
                workers = self.db.execute(
                    "SELECT * FROM swarm_workers WHERE swarm_id=? ORDER BY ordinal ASC",
                    (row["id"],),
                ).fetchall()
                results.append(self.describe_swarm(row, workers))
            return results

    def counts(self, active=False, repo=None):
        result = dict.fromkeys(SWARM_STATES, 0)
        if self.db is None:
            return result
        clauses = []
        params = []
        if active:
            clauses.append(
                "state NOT IN ('succeeded','failed','cancelled','uncertain')"
            )
        if repo:
            clauses.append("cwd=?")
            params.append(str(Path(repo).expanduser().resolve()))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            for row in self.db.execute(
                "SELECT state, COUNT(*) FROM swarms" + where + " GROUP BY state", params
            ):
                if row[0] in result:
                    result[row[0]] = row[1]
        return result

    # ------------------------------------------------------------------
    # Warm Cache Registry (Snapshots & Repo Caches)
    # ------------------------------------------------------------------

    def save_cache(
        self,
        repo_key,
        lockfile_hash,
        strategy,
        cwd="",
        repo_url="",
        cache_id="",
        seed_sandbox_id="",
        snapshot_id="",
        base_commit="",
        image="",
        status="ready",
    ):
        now = time.time()
        with self.transaction():
            self._conn().execute(
                """INSERT INTO swarm_caches (
                    repo_key, lockfile_hash, strategy, cwd, repo_url, cache_id,
                    seed_sandbox_id, snapshot_id, base_commit, image, created, last_used, hits, status
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?)
                ON CONFLICT(repo_key, lockfile_hash, strategy) DO UPDATE SET
                    cwd=excluded.cwd,
                    repo_url=excluded.repo_url,
                    cache_id=excluded.cache_id,
                    seed_sandbox_id=excluded.seed_sandbox_id,
                    snapshot_id=excluded.snapshot_id,
                    base_commit=excluded.base_commit,
                    image=excluded.image,
                    last_used=excluded.last_used,
                    status=excluded.status""",
                (
                    str(repo_key),
                    str(lockfile_hash),
                    str(strategy),
                    str(cwd or ""),
                    str(repo_url or ""),
                    str(cache_id or ""),
                    str(seed_sandbox_id or ""),
                    str(snapshot_id or ""),
                    str(base_commit or ""),
                    str(image or ""),
                    now,
                    now,
                    str(status),
                ),
            )

    def record_cache_hit(self, repo_key, lockfile_hash, strategy):
        with self.transaction():
            self._conn().execute(
                "UPDATE swarm_caches SET hits=hits+1, last_used=? WHERE repo_key=? AND lockfile_hash=? AND strategy=?",
                (time.time(), str(repo_key), str(lockfile_hash), str(strategy)),
            )

    def invalidate_cache(self, repo_key, lockfile_hash, strategy):
        with self.transaction():
            self._conn().execute(
                "UPDATE swarm_caches SET status='stale', last_used=? WHERE repo_key=? AND lockfile_hash=? AND strategy=?",
                (time.time(), str(repo_key), str(lockfile_hash), str(strategy)),
            )

    def lookup_cache(self, repo_key, lockfile_hash, strategy=None):
        if self.db is None:
            return None
        with self._lock:
            if strategy:
                row = self.db.execute(
                    "SELECT * FROM swarm_caches WHERE repo_key=? AND lockfile_hash=? AND strategy=? AND status='ready'",
                    (str(repo_key), str(lockfile_hash), str(strategy)),
                ).fetchone()
                return dict(row) if row else None
            row = self.db.execute(
                "SELECT * FROM swarm_caches WHERE repo_key=? AND lockfile_hash=? AND status='ready' ORDER BY last_used DESC LIMIT 1",
                (str(repo_key), str(lockfile_hash)),
            ).fetchone()
            return dict(row) if row else None

    def list_caches(self, repo=None, limit=50):
        if self.db is None:
            return []
        limit = max(1, min(200, int(limit)))
        with self._lock:
            if repo:
                resolved = str(Path(repo).expanduser().resolve())
                rows = self.db.execute(
                    "SELECT * FROM swarm_caches WHERE cwd=? ORDER BY last_used DESC LIMIT ?",
                    (resolved, limit),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT * FROM swarm_caches ORDER BY last_used DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(row) for row in rows]
