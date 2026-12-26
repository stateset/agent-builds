"""Rust Cargo workspace discovery, DAG sharding, delta packaging and diagnostics.

Pure Python 3.8+ standard library implementation: inspects Cargo.toml manifests
and git status directly without spawning local ``cargo`` processes or touching
local CPU budgets.
"""

import fnmatch
import glob
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
from typing import Any, Dict, List, Optional

DEFAULT_MAX_ARCHIVE_BYTES = 100 * 1024 * 1024  # 100 MiB raw
DEFAULT_MAX_DELTA_BYTES = 50 * 1024 * 1024  # 50 MiB raw
MAX_BUILDRIGNORE_BYTES = 64 * 1024
BUILDRIGNORE_FILENAME = ".buildrignore"
SKIP_DIRS = frozenset(
    (".git", "target", "node_modules", ".venv", "venv", "__pycache__", ".buildr-sync")
)
WORKER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
VALID_ACTIONS = ("check", "clippy", "test", "build", "verify", "custom")
VALID_SHARD_MODES = ("auto", "package", "action", "single")
VALID_TEST_RUNNERS = ("cargo", "nextest", "auto")

_SSH_REMOTE_RE = re.compile(r"^git@([A-Za-z0-9._-]+):([^/\s]+/.+?)(?:\.git)?$")
_HTTPS_REMOTE_RE = re.compile(
    r"^https://([^/\s@]+@)?([A-Za-z0-9._-]+(?::\d+)?)/(.+?)(?:\.git)?/?$"
)
_RUSTC_ERROR_RE = re.compile(r"^error(?:\[(E\d+)\])?:\s*(.+)$")
_RUSTC_WARN_RE = re.compile(r"^warning(?:\[[^\]]+\])?:\s*(.+)$")
_RUSTC_LOC_RE = re.compile(r"^\s*-->\s*(.+:\d+:\d+)\s*$")
_TEST_FAILED_RE = re.compile(r"^test\s+(.+?)\s+\.\.\.\s+FAILED\s*$")
_TEST_RESULT_RE = re.compile(
    r"^test result:\s+(ok|FAILED)\.\s+(\d+)\s+passed;\s+(\d+)\s+failed;\s+(\d+)\s+ignored;"
)
_NEXTEST_FAIL_RE = re.compile(
    r"^(?:FAIL|TIMEOUT|LEAK)\s+\[[^\]]+\]\s+(?:\(\d+/\d+\)\s+)?(.+?)\s*$"
)
_NEXTEST_SUMMARY_RE = re.compile(
    r"^Summary\s+\[[^\]]+\]\s+\d+\s+tests?\s+run:\s+(.+)$"
)
_NEXTEST_PASSED_RE = re.compile(r"\b(\d+)\s+passed\b")
_NEXTEST_FAILED_RE = re.compile(r"\b(\d+)\s+(?:failed|timed out)\b")
_NEXTEST_SKIPPED_RE = re.compile(r"\b(\d+)\s+skipped\b")


# ---------------------------------------------------------------------------
# Minimal Python 3.8-compatible Cargo.toml parser (no external tomllib needed)
# ---------------------------------------------------------------------------


def _strip_toml_comment(line):
    in_single = False
    in_double = False
    escaped = False
    for index, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                return line[:index]
    return line


def _split_top_level(text, delimiter=","):
    items = []
    buf = []
    depth_brack = 0
    depth_brace = 0
    in_single = False
    in_double = False
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_double:
            buf.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
        elif ch == "'":
            in_single = True
            buf.append(ch)
        elif ch == "[":
            depth_brack += 1
            buf.append(ch)
        elif ch == "]":
            depth_brack = max(0, depth_brack - 1)
            buf.append(ch)
        elif ch == "{":
            depth_brace += 1
            buf.append(ch)
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
            buf.append(ch)
        elif ch == delimiter and depth_brack == 0 and depth_brace == 0:
            items.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        items.append("".join(buf))
    return items


def _find_top_level_char(text, target):
    depth_brack = 0
    depth_brace = 0
    in_single = False
    in_double = False
    escaped = False
    for index, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "[":
            depth_brack += 1
        elif ch == "]":
            depth_brack = max(0, depth_brack - 1)
        elif ch == "{":
            depth_brace += 1
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
        elif ch == target and depth_brack == 0 and depth_brace == 0:
            return index
    return -1


def _parse_toml_string(token):
    token = token.strip()
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        inner = token[1:-1]
        return bytes(inner, "utf-8").decode("unicode_escape")
    if len(token) >= 2 and token[0] == "'" and token[-1] == "'":
        return token[1:-1]
    return token


def _parse_toml_value(raw):
    value = raw.strip()
    if not value:
        return ""
    if value in ("true", "false"):
        return value == "true"
    if (value.startswith('"') and value.endswith('"')) or (
        value.startswith("'") and value.endswith("'")
    ):
        return _parse_toml_string(value)
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [
            _parse_toml_value(part)
            for part in _split_top_level(inner, ",")
            if part.strip()
        ]
    if value.startswith("{") and value.endswith("}"):
        inner = value[1:-1].strip()
        result: Dict[str, Any] = {}
        if not inner:
            return result
        for pair in _split_top_level(inner, ","):
            pair = pair.strip()
            if not pair:
                continue
            eq = _find_top_level_char(pair, "=")
            if eq > 0:
                k = _parse_toml_string(pair[:eq].strip())
                v = _parse_toml_value(pair[eq + 1 :].strip())
                result[k] = v
        return result
    if re.fullmatch(r"[+-]?\d+", value):
        return int(value)
    return value


def _split_toml_key(header):
    parts = []
    buf = []
    in_single = False
    in_double = False
    for ch in header:
        if in_double:
            if ch == '"':
                in_double = False
            else:
                buf.append(ch)
        elif in_single:
            if ch == "'":
                in_single = False
            else:
                buf.append(ch)
        elif ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == ".":
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf).strip())
    return [p for p in parts if p]


def parse_cargo_toml(text):
    """Parse Cargo.toml tables relevant to workspace & dependency discovery."""
    root: Dict[str, Any] = {}
    current = root
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        raw_line = _strip_toml_comment(lines[idx]).strip()
        idx += 1
        if not raw_line:
            continue
        if raw_line.startswith("[[") and raw_line.endswith("]]"):
            keys = _split_toml_key(raw_line[2:-2].strip())
            target = root
            for key in keys[:-1]:
                target = target.setdefault(key, {})
                if isinstance(target, list):
                    target = target[-1]
            arr = target.setdefault(keys[-1], [])
            entry: Dict[str, Any] = {}
            arr.append(entry)
            current = entry
            continue
        if raw_line.startswith("[") and raw_line.endswith("]"):
            keys = _split_toml_key(raw_line[1:-1].strip())
            target = root
            for key in keys:
                nxt = target.get(key)
                if not isinstance(nxt, dict):
                    nxt = {}
                    target[key] = nxt
                target = nxt
            current = target
            continue
        eq = _find_top_level_char(raw_line, "=")
        if eq <= 0:
            continue
        key_expr = raw_line[:eq].strip()
        val_expr = raw_line[eq + 1 :].strip()
        # Handle multi-line arrays / inline tables
        while _unbalanced_delimiters(val_expr) and idx < len(lines):
            val_expr += " " + _strip_toml_comment(lines[idx]).strip()
            idx += 1
        keys = _split_toml_key(key_expr)
        target = current
        for key in keys[:-1]:
            nxt = target.get(key)
            if not isinstance(nxt, dict):
                nxt = {}
                target[key] = nxt
            target = nxt
        target[keys[-1]] = _parse_toml_value(val_expr)
    return root


def _unbalanced_delimiters(expr):
    brack = 0
    brace = 0
    in_single = False
    in_double = False
    escaped = False
    for ch in expr:
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "[":
            brack += 1
        elif ch == "]":
            brack -= 1
        elif ch == "{":
            brace += 1
        elif ch == "}":
            brace -= 1
    return brack > 0 or brace > 0


# ---------------------------------------------------------------------------
# Git Metadata & Clean Workspace Discovery
# ---------------------------------------------------------------------------


def _git(cwd, args, binary=False, timeout=15):
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd)] + list(args),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=not binary,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    return res.stdout


def normalize_git_remote_https(raw_remote):
    """Convert an origin URL into an anonymous https:// URL for cache keys (never embeds tokens)."""
    if not raw_remote:
        return None
    text = raw_remote.strip()
    m = _SSH_REMOTE_RE.match(text)
    if m:
        return "https://{}/{}".format(m.group(1).lower(), m.group(2))
    m = _HTTPS_REMOTE_RE.match(text)
    if m:
        return "https://{}/{}".format(m.group(2).lower(), m.group(3))
    return None


def git_info(cwd):
    root = _git(cwd, ["rev-parse", "--show-toplevel"])
    if not root:
        return dict(
            is_git=False,
            git_root=None,
            head=None,
            branch=None,
            remote_url=None,
            dirty=None,
        )
    git_root = str(Path(root.strip()).resolve())
    head = (_git(cwd, ["rev-parse", "HEAD"]) or "").strip() or None
    branch = (_git(cwd, ["rev-parse", "--abbrev-ref", "HEAD"]) or "").strip() or None
    if branch == "HEAD":
        branch = None
    remote_raw = (_git(cwd, ["config", "--get", "remote.origin.url"]) or "").strip()
    status = _git(cwd, ["status", "--porcelain=v1", "--untracked-files=normal"])
    return dict(
        is_git=True,
        git_root=git_root,
        head=head,
        branch=branch,
        remote_url=normalize_git_remote_https(remote_raw),
        dirty=bool(status and status.strip()),
    )


def _slugify(value, fallback="worker"):
    slug = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    return (slug or fallback)[:64]


def _extract_dep_specs(manifest):
    deps = []
    for section in ("dependencies", "dev-dependencies", "build-dependencies"):
        block = manifest.get(section)
        if isinstance(block, dict):
            for key, spec in block.items():
                deps.append((key, spec))
    target_block = manifest.get("target")
    if isinstance(target_block, dict):
        for cfg in target_block.values():
            if not isinstance(cfg, dict):
                continue
            for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                block = cfg.get(section)
                if isinstance(block, dict):
                    for key, spec in block.items():
                        deps.append((key, spec))
    return deps


def discover_workspace(cwd):
    """Discover Cargo workspace members, internal crate graph, and lockfile hash."""
    root = Path(cwd).expanduser().resolve()
    if not root.is_dir():
        raise ValueError("Working directory does not exist: " + str(cwd))
    manifest_path = root / "Cargo.toml"
    if not manifest_path.is_file():
        raise ValueError("No Cargo.toml found in " + str(root))

    root_manifest = parse_cargo_toml(
        manifest_path.read_text(encoding="utf-8", errors="replace")
    )
    workspace = (
        root_manifest.get("workspace")
        if isinstance(root_manifest.get("workspace"), dict)
        else None
    )
    is_workspace = workspace is not None

    member_dirs = []
    seen_dirs = set()
    excludes = (
        [
            str(p).strip("/")
            for p in (workspace.get("exclude") or [])
            if isinstance(p, str)
        ]
        if workspace
        else []
    )

    def is_excluded(rel_posix):
        return any(
            fnmatch.fnmatch(rel_posix, pat)
            or rel_posix == pat
            or rel_posix.startswith(pat + "/")
            for pat in excludes
        )

    if workspace:
        patterns = workspace.get("members") or []
        for pattern in patterns:
            if not isinstance(pattern, str) or not pattern.strip():
                continue
            clean_pat = pattern.strip().lstrip("./")
            matches = sorted(glob.glob(str(root / clean_pat), recursive=True))
            for candidate in matches:
                path = Path(candidate).resolve()
                try:
                    rel = path.relative_to(root).as_posix()
                except ValueError:
                    continue
                if rel in seen_dirs or is_excluded(rel):
                    continue
                if (path / "Cargo.toml").is_file():
                    seen_dirs.add(rel)
                    member_dirs.append((rel, path))

    if isinstance(root_manifest.get("package"), dict) and "." not in seen_dirs:
        seen_dirs.add(".")
        member_dirs.insert(0, (".", root))

    packages = []
    path_to_pkg = {}
    parsed_members = []
    for rel, path in member_dirs:
        mpath = path / "Cargo.toml"
        parsed = parse_cargo_toml(mpath.read_text(encoding="utf-8", errors="replace"))
        pkg = parsed.get("package")
        if not isinstance(pkg, dict) or not pkg.get("name"):
            continue
        name = str(pkg["name"])
        path_to_pkg[str(path)] = name
        parsed_members.append((rel, path, name, parsed))

    pkg_names = {name for _, _, name, _ in parsed_members}
    for rel, path, name, parsed in parsed_members:
        internal_deps = set()
        for dep_key, spec in _extract_dep_specs(parsed):
            dep_name = dep_key
            if isinstance(spec, dict):
                if isinstance(spec.get("package"), str):
                    dep_name = spec["package"]
                if isinstance(spec.get("path"), str):
                    dep_dir = str((path / spec["path"]).resolve())
                    if dep_dir in path_to_pkg and path_to_pkg[dep_dir] != name:
                        internal_deps.add(path_to_pkg[dep_dir])
                        continue
            if dep_name in pkg_names and dep_name != name:
                internal_deps.add(dep_name)
        pkg_meta = parsed.get("package") or {}
        has_bin = (path / "src" / "main.rs").is_file() or bool(parsed.get("bin"))
        has_lib = (path / "src" / "lib.rs").is_file() or bool(parsed.get("lib"))
        has_tests = (path / "tests").is_dir()
        packages.append(
            dict(
                name=name,
                version=str(pkg_meta.get("version", "0.0.0"))
                if not isinstance(pkg_meta.get("version"), dict)
                else "workspace",
                path=rel,
                has_bin=has_bin,
                has_lib=has_lib,
                has_tests=has_tests,
                internal_deps=sorted(internal_deps),
            )
        )

    # Deterministic lockfile + manifest hash for cache keys
    hasher = hashlib.sha256()
    lockfile = root / "Cargo.lock"
    has_lockfile = lockfile.is_file()
    if has_lockfile:
        hasher.update(b"Cargo.lock\0")
        hasher.update(lockfile.read_bytes())
    hasher.update(b"Cargo.toml\0")
    hasher.update(manifest_path.read_bytes())
    for rel, path, _, _ in sorted(parsed_members, key=lambda item: item[0]):
        if rel == ".":
            continue
        hasher.update((rel + "/Cargo.toml\0").encode("utf-8"))
        hasher.update((path / "Cargo.toml").read_bytes())

    ginfo = git_info(root)
    return dict(
        cwd=str(root),
        is_workspace=is_workspace,
        has_lockfile=has_lockfile,
        lockfile_hash="sha256:" + hasher.hexdigest(),
        packages=packages,
        package_count=len(packages),
        git=ginfo,
    )


# ---------------------------------------------------------------------------
# DAG Validation & Rust Swarm Plan Generation
# ---------------------------------------------------------------------------


def analyze_worker_dag(workers, max_workers=4):
    """Validate worker DAG and compute deterministic topological execution waves."""
    if not isinstance(workers, list) or not workers:
        raise ValueError("At least one swarm worker is required")
    if len(workers) > 64:
        raise ValueError("A swarm plan supports at most 64 workers")
    max_workers = max(1, min(32, int(max_workers)))

    by_id: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for index, raw in enumerate(workers):
        if not isinstance(raw, dict):
            raise ValueError("Worker {} must be an object".format(index + 1))
        wid = str(raw.get("id") or "").strip()
        if not wid or not WORKER_ID_RE.fullmatch(wid):
            raise ValueError(
                "Invalid worker id {!r}; use lowercase letters, digits, ., _ or -".format(
                    wid
                )
            )
        if wid in by_id:
            raise ValueError("Duplicate worker id: " + wid)
        cmd = raw.get("command")
        if (
            not isinstance(cmd, list)
            or not 1 <= len(cmd) <= 128
            or any(
                not isinstance(a, str) or not a or "\0" in a or "\n" in a or "\r" in a
                for a in cmd
            )
        ):
            raise ValueError(
                "Worker {} command must be a bounded literal argv list without newlines".format(
                    wid
                )
            )
        deps = list(dict.fromkeys(raw.get("depends_on") or []))
        if any(not isinstance(d, str) for d in deps):
            raise ValueError("Worker {} depends_on entries must be strings".format(wid))
        artifacts = list(raw.get("artifacts") or [])
        if len(artifacts) > 32:
            raise ValueError("Worker {} may declare at most 32 artifacts".format(wid))
        for art in artifacts:
            if (
                not isinstance(art, str)
                or not art
                or "\0" in art
                or art.startswith("/")
                or ".." in Path(art).parts
            ):
                raise ValueError(
                    "Worker {} artifact must be a relative path inside /workspace: {!r}".format(
                        wid, art
                    )
                )
        normalized = dict(
            id=wid,
            name=str(raw.get("name") or wid)[:128],
            package=raw.get("package"),
            packages=list(
                raw.get("packages") or ([raw["package"]] if raw.get("package") else [])
            ),
            command=list(cmd),
            depends_on=deps,
            artifacts=artifacts,
            timeout_seconds=int(raw["timeout_seconds"])
            if raw.get("timeout_seconds") is not None
            else None,
        )
        by_id[wid] = normalized
        order.append(wid)

    in_degree = {wid: 0 for wid in order}
    dependents: Dict[str, List[str]] = {wid: [] for wid in order}
    edges = []
    for wid in order:
        for dep in by_id[wid]["depends_on"]:
            if dep == wid:
                raise ValueError('Worker "{}" cannot depend on itself'.format(wid))
            if dep not in by_id:
                raise ValueError(
                    'Worker "{}" depends on unknown worker "{}"'.format(wid, dep)
                )
            in_degree[wid] += 1
            dependents[dep].append(wid)
            edges.append(dict(from_worker=dep, to_worker=wid))

    order_pos = {wid: i for i, wid in enumerate(order)}
    ready = sorted(
        [wid for wid, deg in in_degree.items() if deg == 0], key=lambda w: order_pos[w]
    )
    waves = []
    placed = []
    while ready:
        waves.append(ready)
        next_ready = []
        for wid in ready:
            placed.append(wid)
            by_id[wid]["wave"] = len(waves) - 1
            for child in dependents[wid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_ready.append(child)
        ready = sorted(next_ready, key=lambda w: order_pos[w])

    if len(placed) != len(order):
        stuck = [wid for wid in order if wid not in set(placed)]
        raise ValueError(
            "Worker dependency cycle detected involving: " + ", ".join(stuck)
        )

    # Critical path
    longest: Dict[str, int] = {}
    prev: Dict[str, Optional[str]] = {}
    best_end = placed[0]
    best_len = 0
    for wid in placed:
        best_parent: Optional[str] = None
        parent_len = 0
        for dep in by_id[wid]["depends_on"]:
            cand = longest.get(dep, 1)
            if cand > parent_len:
                parent_len = cand
                best_parent = dep
        longest[wid] = parent_len + 1
        prev[wid] = best_parent
        if longest[wid] > best_len:
            best_len = longest[wid]
            best_end = wid
    critical_path = []
    cursor: Optional[str] = best_end
    while cursor is not None:
        critical_path.append(cursor)
        cursor = prev[cursor]
    critical_path.reverse()

    max_width = max((len(w) for w in waves), default=0)
    return dict(
        valid=True,
        workers=[by_id[wid] for wid in order],
        waves=waves,
        edges=edges,
        critical_path=critical_path,
        max_width=max_width,
        total_workers=len(order),
        recommended_pool_size=min(max_width, max_workers),
    )


def _cargo_command(
    action,
    packages=None,
    locked=True,
    release=False,
    extra_args=None,
    test_runner="cargo",
):
    extra = list(extra_args or [])
    has_lock_flag = any(a in ("--locked", "--frozen", "--offline") for a in extra)
    if action == "check":
        cmd = ["cargo", "check", "--all-targets"]
    elif action == "clippy":
        cmd = ["cargo", "clippy", "--all-targets"]
    elif action == "test":
        if test_runner == "nextest" and "--doc" not in extra:
            cmd = ["cargo", "nextest", "run"]
        else:
            cmd = ["cargo", "test"]
    elif action == "build":
        cmd = ["cargo", "build"]
    else:
        raise ValueError("Unsupported cargo action: " + str(action))
    if locked and not has_lock_flag:
        cmd.append("--locked")
    if release and action in ("build", "test", "check"):
        cmd.append("--release")
    if packages:
        for pkg in packages:
            cmd.extend(["-p", pkg])
    if action == "clippy":
        if "--" in extra:
            cmd.extend(extra)
        else:
            cmd.extend(extra + ["--", "-D", "warnings"])
    else:
        cmd.extend(extra)
    return cmd


def _partition_packages(packages, max_shards):
    """Balanced round-robin sharding into at most max_shards groups."""
    if len(packages) <= max_shards:
        return [[pkg] for pkg in packages]
    buckets: List[List[str]] = [[] for _ in range(max_shards)]
    for index, pkg in enumerate(packages):
        buckets[index % max_shards].append(pkg)
    return [b for b in buckets if b]


def plan_rust_swarm(
    cwd,
    action="test",
    packages=None,
    max_workers=4,
    shard_by="auto",
    release=False,
    cargo_args=None,
    custom_workers=None,
    artifacts=None,
    timeout_seconds=1800,
    test_runner="cargo",
):
    """Discover a Rust workspace and plan parallel cloud build workers."""
    if action not in VALID_ACTIONS:
        raise ValueError("action must be one of: " + ", ".join(VALID_ACTIONS))
    if shard_by not in VALID_SHARD_MODES:
        raise ValueError("shard_by must be one of: " + ", ".join(VALID_SHARD_MODES))
    if test_runner not in VALID_TEST_RUNNERS:
        raise ValueError(
            "test_runner must be one of: " + ", ".join(VALID_TEST_RUNNERS)
        )
    max_workers = max(1, min(16, int(max_workers)))
    extra = list(cargo_args or [])
    artifact_list = list(artifacts or [])

    if custom_workers is not None:
        ws = None
        root = Path(cwd).expanduser().resolve()
        if (root / "Cargo.toml").is_file():
            ws = discover_workspace(root)
        else:
            ws = dict(
                cwd=str(root),
                is_workspace=False,
                has_lockfile=False,
                lockfile_hash="sha256:"
                + hashlib.sha256(str(root).encode("utf-8")).hexdigest(),
                packages=[],
                package_count=0,
                git=git_info(root),
            )
        workers_in = []
        for w in custom_workers:
            entry = dict(w)
            if entry.get("timeout_seconds") is None:
                entry["timeout_seconds"] = int(timeout_seconds)
            workers_in.append(entry)
        dag = analyze_worker_dag(workers_in, max_workers=max_workers)
        return dict(
            action="custom",
            shard_by="custom",
            test_runner=test_runner,
            workspace=ws,
            max_workers=max_workers,
            dag=dag,
        )

    ws = discover_workspace(cwd)
    all_pkgs = [p["name"] for p in ws["packages"]]
    if packages:
        requested = list(dict.fromkeys(packages))
        missing = [p for p in requested if p not in set(all_pkgs)]
        if missing:
            raise ValueError(
                "Unknown Cargo package(s) in workspace: " + ", ".join(missing)
            )
        selected = requested
    else:
        selected = all_pkgs

    locked = ws["has_lockfile"]
    workers_in = []

    if action == "verify":
        # Parallelize check, clippy, and test across cloud workers!
        if (
            len(selected) <= 1
            or shard_by == "action"
            or (shard_by == "auto" and max_workers <= 3)
        ):
            pkg_scope = selected if packages else None
            workers_in.append(
                dict(
                    id="cargo-check",
                    name="cargo check",
                    packages=selected,
                    command=_cargo_command(
                        "check",
                        pkg_scope,
                        locked=locked,
                        release=release,
                        extra_args=extra,
                    ),
                    depends_on=[],
                    artifacts=[],
                    timeout_seconds=int(timeout_seconds),
                )
            )
            workers_in.append(
                dict(
                    id="cargo-clippy",
                    name="cargo clippy",
                    packages=selected,
                    command=_cargo_command(
                        "clippy",
                        pkg_scope,
                        locked=locked,
                        release=False,
                        extra_args=extra,
                    ),
                    depends_on=[],
                    artifacts=[],
                    timeout_seconds=int(timeout_seconds),
                )
            )
            test_cmd = _cargo_command(
                "test",
                pkg_scope,
                locked=locked,
                release=release,
                extra_args=extra,
                test_runner=test_runner,
            )
            workers_in.append(
                dict(
                    id="cargo-test",
                    name="cargo nextest run"
                    if test_cmd[:2] == ["cargo", "nextest"]
                    else "cargo test",
                    packages=selected,
                    command=test_cmd,
                    depends_on=[],
                    artifacts=artifact_list,
                    timeout_seconds=int(timeout_seconds),
                )
            )
        else:
            # Dedicated clippy worker + parallel per-package/sharded test workers
            test_budget = max(1, max_workers - 1)
            shards = _partition_packages(selected, test_budget)
            pkg_scope = selected if packages else None
            workers_in.append(
                dict(
                    id="cargo-clippy",
                    name="cargo clippy (workspace)",
                    packages=selected,
                    command=_cargo_command(
                        "clippy",
                        pkg_scope,
                        locked=locked,
                        release=False,
                        extra_args=extra,
                    ),
                    depends_on=[],
                    artifacts=[],
                    timeout_seconds=int(timeout_seconds),
                )
            )
            for idx, group in enumerate(shards, 1):
                wid = "test-" + (
                    _slugify(group[0]) if len(group) == 1 else "shard-{}".format(idx)
                )
                test_cmd = _cargo_command(
                    "test",
                    group,
                    locked=locked,
                    release=release,
                    extra_args=extra,
                    test_runner=test_runner,
                )
                runner_prefix = (
                    "cargo nextest run -p "
                    if test_cmd[:2] == ["cargo", "nextest"]
                    else "cargo test -p "
                )
                label = runner_prefix + " ".join(group)
                workers_in.append(
                    dict(
                        id=wid,
                        name=label[:128],
                        package=group[0] if len(group) == 1 else None,
                        packages=group,
                        command=test_cmd,
                        depends_on=[],
                        artifacts=artifact_list if idx == 1 else [],
                        timeout_seconds=int(timeout_seconds),
                    )
                )
    else:
        if shard_by == "single" or len(selected) <= 1:
            pkg_scope = selected if (packages or len(selected) == 1) else None
            wid = _slugify(
                (selected[0] + "-" + action)
                if len(selected) == 1
                else ("workspace-" + action)
            )
            cmd = _cargo_command(
                action,
                pkg_scope,
                locked=locked,
                release=release,
                extra_args=extra,
                test_runner=test_runner,
            )
            label_action = (
                "nextest run" if cmd[:2] == ["cargo", "nextest"] else action
            )
            workers_in.append(
                dict(
                    id=wid,
                    name="cargo {} ({})".format(
                        label_action, selected[0] if len(selected) == 1 else "workspace"
                    )[:128],
                    package=selected[0] if len(selected) == 1 else None,
                    packages=selected,
                    command=cmd,
                    depends_on=[],
                    artifacts=artifact_list,
                    timeout_seconds=int(timeout_seconds),
                )
            )
        else:
            shards = _partition_packages(selected, max_workers)
            for idx, group in enumerate(shards, 1):
                wid = _slugify(
                    (group[0] + "-" + action)
                    if len(group) == 1
                    else "{}-shard-{}".format(action, idx)
                )
                cmd = _cargo_command(
                    action,
                    group,
                    locked=locked,
                    release=release,
                    extra_args=extra,
                    test_runner=test_runner,
                )
                label_action = (
                    "nextest run" if cmd[:2] == ["cargo", "nextest"] else action
                )
                workers_in.append(
                    dict(
                        id=wid,
                        name=("cargo {} -p ".format(label_action) + " ".join(group))[
                            :128
                        ],
                        package=group[0] if len(group) == 1 else None,
                        packages=group,
                        command=cmd,
                        depends_on=[],
                        artifacts=artifact_list
                        if (idx == 1 or len(shards) == 1)
                        else [],
                        timeout_seconds=int(timeout_seconds),
                    )
                )

    dag = analyze_worker_dag(workers_in, max_workers=max_workers)
    return dict(
        action=action,
        shard_by=shard_by,
        release=bool(release),
        test_runner=test_runner,
        workspace=ws,
        max_workers=max_workers,
        dag=dag,
    )


# ---------------------------------------------------------------------------
# Clean Archive & Incremental Dirty-Delta Workspace Packaging
# ---------------------------------------------------------------------------


def _is_skipped_rel(rel_posix):
    parts = Path(rel_posix).parts
    return any(part in SKIP_DIRS for part in parts)


def _glob_to_regex(pattern):
    """Compile a gitignore-style glob pattern (supporting ``**``, ``*``, ``?``, ``[...]``) to regex."""
    out = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                inner = pattern[i + 1 : j]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                out.append("[" + inner + "]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def load_buildrignore(root):
    """Parse optional ``<root>/.buildrignore`` into ordered ignore/negation rules."""
    ignore_file = Path(root) / BUILDRIGNORE_FILENAME
    if not ignore_file.is_file():
        return []
    try:
        if ignore_file.stat().st_size > MAX_BUILDRIGNORE_BYTES:
            return []
        text = ignore_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    rules = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        negated = False
        if line.startswith("!"):
            negated = True
            line = line[1:].strip()
        elif line.startswith("\\#") or line.startswith("\\!"):
            line = line[1:]
        if not line:
            continue
        dir_only = line.endswith("/")
        while line.endswith("/"):
            line = line[:-1]
        anchored = line.startswith("/")
        while line.startswith("/"):
            line = line[1:]
        if line.startswith("./"):
            line = line[2:]
        if not line:
            continue
        has_slash = "/" in line
        rules.append(
            (
                negated,
                dir_only,
                anchored or has_slash,
                line,
                _glob_to_regex(line),
            )
        )
    return rules


def _rule_matches_path(rel_posix, rule, is_dir=False):
    _, dir_only, path_scoped, _, regex = rule
    parts = rel_posix.split("/")
    if is_dir:
        if path_scoped:
            for idx in range(1, len(parts) + 1):
                if regex.match("/".join(parts[:idx])):
                    return True
            return False
        return any(regex.match(part) for part in parts)

    dir_parts = parts[:-1]
    if dir_only:
        if path_scoped:
            for idx in range(1, len(parts)):
                if regex.match("/".join(parts[:idx])):
                    return True
            return False
        return any(regex.match(part) for part in dir_parts)

    if path_scoped:
        if regex.match(rel_posix):
            return True
        for idx in range(1, len(parts)):
            if regex.match("/".join(parts[:idx])):
                return True
        return False

    if regex.match(parts[-1]):
        return True
    return any(regex.match(part) for part in dir_parts)


def _is_buildrignored(rel_posix, rules, is_dir=False):
    if not rules:
        return False
    ignored = False
    for rule in rules:
        if _rule_matches_path(rel_posix, rule, is_dir=is_dir):
            ignored = not rule[0]
    return ignored


def _safe_member_path(root, rel_posix):
    if not rel_posix or rel_posix.startswith("/") or ".." in Path(rel_posix).parts:
        return None
    if _is_skipped_rel(rel_posix):
        return None
    candidate = root / rel_posix
    if not candidate.exists() and not candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve()
        resolved.relative_to(root)
    except (OSError, ValueError):
        return None
    if resolved.is_dir() and not candidate.is_symlink():
        return None
    return candidate


def collect_workspace_files(cwd):
    """Collect clean source files (tracked + untracked non-ignored), excluding target/, .git/, and .buildrignore matches."""
    root = Path(cwd).expanduser().resolve()
    ignore_rules = load_buildrignore(root)
    ginfo = git_info(root)
    paths = []
    if ginfo["is_git"]:
        raw = _git(
            root, ["ls-files", "-co", "--exclude-standard", "-z", "."], binary=True
        )
        if raw is not None:
            for item in raw.split(b"\0"):
                if not item:
                    continue
                rel = item.decode("utf-8", errors="surrogateescape")
                if _is_buildrignored(rel, ignore_rules):
                    continue
                if _safe_member_path(root, rel) is not None:
                    paths.append(rel)
            return sorted(set(paths))
    has_negations = any(rule[0] for rule in ignore_rules)
    for dirpath, dirnames, filenames in os.walk(str(root)):
        base = Path(dirpath)
        kept_dirs = []
        for d in sorted(dirnames):
            if d in SKIP_DIRS:
                continue
            if ignore_rules and not has_negations:
                try:
                    drel = (base / d).relative_to(root).as_posix()
                except ValueError:
                    continue
                if _is_buildrignored(drel, ignore_rules, is_dir=True):
                    continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            full = base / fname
            try:
                rel = full.relative_to(root).as_posix()
            except ValueError:
                continue
            if _is_buildrignored(rel, ignore_rules):
                continue
            if _safe_member_path(root, rel) is not None:
                paths.append(rel)
    return sorted(set(paths))


def _tar_gz_files(root, rel_paths, max_bytes):
    buf = io.BytesIO()
    raw_bytes = 0
    file_count = 0
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=5) as tar:
        for rel in sorted(set(rel_paths)):
            full = _safe_member_path(root, rel)
            if full is None:
                continue
            st = full.lstat()
            if full.is_symlink():
                # Only include internal symlinks that resolve inside root
                target = os.readlink(str(full))
                info = tarfile.TarInfo(name=rel)
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tar.addfile(info)
                file_count += 1
                continue
            if not full.is_file():
                continue
            raw_bytes += st.st_size
            if raw_bytes > max_bytes:
                raise ValueError(
                    "Workspace source exceeds sync limit ({:.1f} MiB > {:.1f} MiB); add large generated or non-Rust directories to .gitignore or .buildrignore".format(
                        raw_bytes / (1024.0 * 1024.0), max_bytes / (1024.0 * 1024.0)
                    )
                )
            info = tar.gettarinfo(str(full), arcname=rel)
            info.uid = 1001
            info.gid = 1001
            info.uname = "sandbox"
            info.gname = "sandbox"
            with full.open("rb") as handle:
                tar.addfile(info, handle)
            file_count += 1
    compressed = buf.getvalue()
    return dict(
        archive_bytes=compressed,
        file_count=file_count,
        raw_bytes=raw_bytes,
        compressed_bytes=len(compressed),
        sha256=hashlib.sha256(compressed).hexdigest(),
    )


def pack_workspace_archive(cwd, max_bytes=DEFAULT_MAX_ARCHIVE_BYTES):
    """Pack clean workspace source files (no target/, no .git/) as tar.gz."""
    root = Path(cwd).expanduser().resolve()
    files = collect_workspace_files(root)
    if not files:
        raise ValueError("No source files found to sync in " + str(root))
    packed = _tar_gz_files(root, files, max_bytes=max_bytes)
    packed["mode"] = "archive"
    packed["git"] = git_info(root)
    return packed


def pack_git_delta(cwd, base_commit, max_bytes=DEFAULT_MAX_DELTA_BYTES):
    """Pack only files modified/added/deleted relative to ``base_commit``.

    Using an overlay tar.gz + deleted-paths list handles binary files, renames,
    unpushed commits, and dirty working trees while preserving untouched mtimes
    in the remote sandbox so Cargo performs true incremental recompilation.
    """
    root = Path(cwd).expanduser().resolve()
    if not base_commit or not re.fullmatch(
        r"[0-9a-fA-F]{7,40}", str(base_commit).strip()
    ):
        return dict(can_delta=False, reason="Invalid or absent base commit")
    commit = str(base_commit).strip()
    if _git(root, ["cat-file", "-e", commit + "^{commit}"]) is None:
        return dict(
            can_delta=False,
            reason="Base commit {} is not present in local git history".format(
                commit[:12]
            ),
        )

    changed_raw = _git(
        root,
        ["diff", "--relative", "--name-only", "--diff-filter=ACMRTUXB", "-z", commit],
        binary=True,
    )
    deleted_raw = _git(
        root,
        ["diff", "--relative", "--name-only", "--diff-filter=D", "-z", commit],
        binary=True,
    )
    untracked_raw = _git(
        root, ["ls-files", "--others", "--exclude-standard", "-z", "."], binary=True
    )
    if changed_raw is None or deleted_raw is None or untracked_raw is None:
        return dict(
            can_delta=False, reason="Could not compute git delta from " + commit[:12]
        )

    ignore_rules = load_buildrignore(root)

    changed = []
    for blob in (changed_raw, untracked_raw):
        for item in blob.split(b"\0"):
            if not item:
                continue
            rel = item.decode("utf-8", errors="surrogateescape")
            if _is_buildrignored(rel, ignore_rules):
                continue
            if _safe_member_path(root, rel) is not None:
                changed.append(rel)

    deleted = []
    for item in deleted_raw.split(b"\0"):
        if not item:
            continue
        rel = item.decode("utf-8", errors="surrogateescape")
        if (
            rel
            and not rel.startswith("/")
            and ".." not in Path(rel).parts
            and not _is_skipped_rel(rel)
            and not _is_buildrignored(rel, ignore_rules)
        ):
            deleted.append(rel)

    changed_unique = sorted(set(changed))
    deleted_unique = sorted(set(deleted) - set(changed_unique))
    packed = (
        _tar_gz_files(root, changed_unique, max_bytes=max_bytes)
        if changed_unique
        else dict(
            archive_bytes=b"",
            file_count=0,
            raw_bytes=0,
            compressed_bytes=0,
            sha256=hashlib.sha256(b"").hexdigest(),
        )
    )
    return dict(
        can_delta=True,
        mode="delta",
        base_commit=commit,
        changed_files=changed_unique,
        deleted_files=deleted_unique,
        **packed,
    )


# ---------------------------------------------------------------------------
# Structured Rust Compiler & Test Diagnostics Parser
# ---------------------------------------------------------------------------


def parse_rust_diagnostics(text):
    """Extract structured compiler errors, warning count, and test failures from Cargo logs."""
    errors: List[Dict[str, Any]] = []
    warnings = 0
    failed_tests: List[str] = []
    passed_tests = 0
    failed_test_count = 0
    ignored_tests = 0
    seen_failed = set()

    lines = str(text or "").splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        m_err = _RUSTC_ERROR_RE.match(stripped)
        if m_err:
            code = m_err.group(1)
            msg = m_err.group(2).strip()
            if msg.startswith("could not compile") or msg.startswith("aborting due to"):
                continue
            location = None
            for lookahead in range(index + 1, min(len(lines), index + 4)):
                m_loc = _RUSTC_LOC_RE.match(lines[lookahead])
                if m_loc:
                    location = m_loc.group(1).strip()
                    break
            if len(errors) < 25:
                errors.append(dict(code=code, message=msg[:300], location=location))
            continue

        m_warn = _RUSTC_WARN_RE.match(stripped)
        if m_warn:
            wmsg = m_warn.group(1)
            if not re.match(r"^`[^`]+`.*generated \d+ warning", wmsg):
                warnings += 1
            continue

        m_fail = _TEST_FAILED_RE.match(stripped)
        if m_fail:
            name = m_fail.group(1).strip()
            if name not in seen_failed and len(failed_tests) < 50:
                seen_failed.add(name)
                failed_tests.append(name)
            continue

        m_nx_fail = _NEXTEST_FAIL_RE.match(stripped)
        if m_nx_fail:
            name = m_nx_fail.group(1).strip()
            if name not in seen_failed and len(failed_tests) < 50:
                seen_failed.add(name)
                failed_tests.append(name)
            continue

        m_res = _TEST_RESULT_RE.match(stripped)
        if m_res:
            passed_tests += int(m_res.group(2))
            failed_test_count += int(m_res.group(3))
            ignored_tests += int(m_res.group(4))
            continue

        m_nx_sum = _NEXTEST_SUMMARY_RE.match(stripped)
        if m_nx_sum:
            tail = m_nx_sum.group(1)
            mp = _NEXTEST_PASSED_RE.search(tail)
            if mp:
                passed_tests += int(mp.group(1))
            for mf in _NEXTEST_FAILED_RE.finditer(tail):
                failed_test_count += int(mf.group(1))
            ms = _NEXTEST_SKIPPED_RE.search(tail)
            if ms:
                ignored_tests += int(ms.group(1))

    parts = []
    if errors:
        codes = sorted({str(e["code"]) for e in errors if e.get("code")})
        suffix = " ({})".format(", ".join(codes[:5])) if codes else ""
        parts.append(
            "{} error{}{}".format(len(errors), "" if len(errors) == 1 else "s", suffix)
        )
    if warnings:
        parts.append("{} warning{}".format(warnings, "" if warnings == 1 else "s"))
    if passed_tests or failed_test_count or ignored_tests:
        parts.append(
            "{} passed, {} failed, {} ignored".format(
                passed_tests, failed_test_count, ignored_tests
            )
        )
    summary = "; ".join(parts) if parts else "no structured rustc/test diagnostics"

    return dict(
        error_count=len(errors),
        warning_count=warnings,
        errors=errors,
        passed_tests=passed_tests,
        failed_test_count=max(failed_test_count, len(failed_tests)),
        ignored_tests=ignored_tests,
        failed_tests=failed_tests,
        summary=summary,
    )
