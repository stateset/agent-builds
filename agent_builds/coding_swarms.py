"""Multi-agent AI coding swarms, patch-verified Cloud Rust builds, and multi-repo fleets.

Orchestrates StateSet Managed Cloud Swarms (``agy``, ``claude-code``, ``codex``,
``gemini-cli``, ``opencode``) over one or more local/remote repositories,
collects unified git patches without ever auto-mutating the local checkout,
and optionally verifies those patches inside isolated ``sandbox-rust`` cloud
build swarms (0 local CPU/RAM reservations).
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

from .execution_policy import check_cwd
from .rust_workspace import (
    VALID_ACTIONS,
    VALID_TEST_RUNNERS,
    discover_workspace,
    git_info,
)
from .sandbox_client import (
    SandboxApiError,
    SandboxClient,
    encode_shell_script,
    normalize_base_url,
    resolve_config,
)
from .source import capture as capture_source, changed as source_changed
from .swarm_store import SWARM_TERMINAL, WORKER_TERMINAL, validate_handle

VALID_CODING_PRESETS = (
    "code-review",
    "security-audit",
    "feature-ship",
    "bug-triage",
    "pr-hardening",
    "commerce-ops",
)
VALID_EGRESS_PROFILES = ("none", "package-registries", "github-only", "default")
VALID_SIDECAR_SERVICES = (
    "postgres",
    "redis",
    "playwright",
    "localstack",
    "mailpit",
    "mock-stripe",
)
VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
VALID_AGENT_MODES = ("accept-edits", "auto", "plan")
VALID_FLEET_KINDS = ("code", "build", "code+rust")
VALID_RUST_VERIFY_STRATEGIES = ("combined", "per_worker")
VALID_EXECUTION_MODES = ("managed", "direct")
VALID_INFERENCE_PROVIDERS = ("anthropic", "openai")
DEFAULT_EXECUTION_MODE = "managed"
DEFAULT_CODING_PROVIDER = "agy"
_INFERENCE_SECRET_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,255}$")
DEFAULT_CODING_BUDGET_USD = 5.0
DEFAULT_FLEET_MAX_PARALLEL = 4
_PROVIDER_TEMPLATES = {
    "agy": "agy",
    "claude-code": "claude-code",
}
_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAX_PATCH_BYTES = 8 * 1024 * 1024

EGRESS_PROFILES_INFO = {
    "none": "No outbound internet egress (read-only analysis/review).",
    "package-registries": "Outbound access limited to package registries (crates.io, npm, PyPI, GitHub raw).",
    "github-only": "Outbound access limited to GitHub API and git hosts.",
    "default": "Standard sandbox egress policy.",
}

CODING_PRESETS: Dict[str, Dict[str, Any]] = {
    "code-review": {
        "id": "code-review",
        "name": "Code Review Swarm",
        "description": "Parallel architecture, security, performance, and test reviewers fan into a prioritized remediation plan.",
        "category": "engineering",
        "default_concurrency": 4,
        "default_egress_profile": "none",
        "workers": [
            {
                "id": "arch",
                "role": "architecture-reviewer",
                "prompt": "Review system boundaries, module coupling, public API contracts, backwards compatibility, and error handling. Cite concrete files and line ranges.",
                "depends_on": [],
                "effort": "high",
                "egress_profile": "none",
            },
            {
                "id": "security",
                "role": "security-reviewer",
                "prompt": "Inspect authentication, authorization, tenant isolation, input validation, injection vectors, and secret handling. Report concrete exploit paths and severities.",
                "depends_on": [],
                "effort": "xhigh",
                "egress_profile": "none",
            },
            {
                "id": "performance",
                "role": "performance-reviewer",
                "prompt": "Analyze algorithmic complexity, allocations, lock contention, concurrency limits, and hot-path latency regressions.",
                "depends_on": [],
                "effort": "high",
                "egress_profile": "none",
            },
            {
                "id": "tests",
                "role": "test-reviewer",
                "prompt": "Audit test coverage, edge-case assertions, failure-mode verification, determinism, and missing regression tests.",
                "depends_on": [],
                "effort": "medium",
                "egress_profile": "none",
            },
            {
                "id": "remediation",
                "role": "remediation-planner",
                "prompt": "Deduplicate and prioritize all findings from the reviewers into Must-Fix, Should-Fix, and Follow-Up items with exact file targets.",
                "depends_on": ["arch", "security", "performance", "tests"],
                "effort": "xhigh",
                "egress_profile": "none",
            },
        ],
    },
    "security-audit": {
        "id": "security-audit",
        "name": "Security Audit Swarm",
        "description": "Parallel auth/tenancy, injection/secrets, and supply-chain/egress auditors converge into a unified threat synthesis.",
        "category": "security",
        "default_concurrency": 3,
        "default_egress_profile": "none",
        "workers": [
            {
                "id": "auth-tenancy",
                "role": "auth-tenancy-auditor",
                "prompt": "Audit authentication flows, token validation, RBAC enforcement, cross-tenant data isolation, and sandbox boundary controls.",
                "depends_on": [],
                "effort": "xhigh",
                "egress_profile": "none",
            },
            {
                "id": "injection-secrets",
                "role": "injection-secrets-auditor",
                "prompt": "Audit command execution, shell quoting, SQL queries, SSRF, path traversal, deserialization, and secret lifecycle.",
                "depends_on": [],
                "effort": "xhigh",
                "egress_profile": "none",
            },
            {
                "id": "supply-chain-egress",
                "role": "supply-chain-egress-auditor",
                "prompt": "Audit third-party dependencies, container images, outbound egress policies, and untrusted input ingestion.",
                "depends_on": [],
                "effort": "high",
                "egress_profile": "none",
            },
            {
                "id": "threat-synthesis",
                "role": "threat-model-synthesizer",
                "prompt": "Correlate findings into attack chains, severity rankings, and concrete hardening patches.",
                "depends_on": [
                    "auth-tenancy",
                    "injection-secrets",
                    "supply-chain-egress",
                ],
                "effort": "xhigh",
                "egress_profile": "none",
            },
        ],
    },
    "feature-ship": {
        "id": "feature-ship",
        "name": "Feature Ship Swarm",
        "description": "Parallel design and test specification feed implementation, followed by an independent verification wave.",
        "category": "engineering",
        "default_concurrency": 2,
        "default_egress_profile": "package-registries",
        "workers": [
            {
                "id": "design",
                "role": "feature-designer",
                "prompt": "Inspect the codebase and produce a concise technical design: affected files, public interfaces, compatibility constraints, and edge cases.",
                "depends_on": [],
                "effort": "high",
                "egress_profile": "none",
            },
            {
                "id": "test-spec",
                "role": "test-specifier",
                "prompt": "Define acceptance criteria and concrete test cases covering happy paths, boundaries, and failure recovery.",
                "depends_on": [],
                "effort": "medium",
                "egress_profile": "none",
            },
            {
                "id": "implement",
                "role": "feature-implementer",
                "prompt": "Implement the feature and automated tests according to the design and test specification. Keep edits minimal and idiomatic.",
                "depends_on": ["design", "test-spec"],
                "effort": "xhigh",
                "egress_profile": "package-registries",
            },
            {
                "id": "verify",
                "role": "feature-verifier",
                "prompt": "Verify the implementation against the design and test spec: build, types, tests, edge cases, and regressions.",
                "depends_on": ["implement"],
                "effort": "high",
                "egress_profile": "package-registries",
            },
        ],
    },
    "bug-triage": {
        "id": "bug-triage",
        "name": "Bug Triage Swarm",
        "description": "Parallel reproduction, root-cause investigation, and blast-radius analysis converge into a surgical fix plan.",
        "category": "engineering",
        "default_concurrency": 3,
        "default_egress_profile": "default",
        "workers": [
            {
                "id": "reproduce",
                "role": "bug-reproducer",
                "prompt": "Establish a minimal, deterministic reproduction of the bug.",
                "depends_on": [],
                "effort": "high",
                "egress_profile": "package-registries",
            },
            {
                "id": "root-cause",
                "role": "root-cause-investigator",
                "prompt": "Trace execution paths and state transitions to pinpoint the exact root cause.",
                "depends_on": [],
                "effort": "xhigh",
                "egress_profile": "none",
            },
            {
                "id": "blast-radius",
                "role": "blast-radius-analyst",
                "prompt": "Assess affected callers, data integrity risks, sibling patterns, and rollback options.",
                "depends_on": [],
                "effort": "medium",
                "egress_profile": "none",
            },
            {
                "id": "fix-plan",
                "role": "fix-planner",
                "prompt": "Combine reproduction, root cause, and blast radius into a minimal fix and regression test plan.",
                "depends_on": ["reproduce", "root-cause", "blast-radius"],
                "effort": "xhigh",
                "egress_profile": "none",
            },
        ],
    },
    "pr-hardening": {
        "id": "pr-hardening",
        "name": "PR Hardening Swarm",
        "description": "Parallel diff audit, edge-case probing, and docs/contract verification feed a merge release gate.",
        "category": "engineering",
        "default_concurrency": 3,
        "default_egress_profile": "github-only",
        "workers": [
            {
                "id": "diff-audit",
                "role": "diff-auditor",
                "prompt": "Audit every changed file for unintended edits, missing error handling, concurrency hazards, and scope creep.",
                "depends_on": [],
                "effort": "high",
                "egress_profile": "github-only",
            },
            {
                "id": "edge-cases",
                "role": "edge-case-prober",
                "prompt": "Probe boundary conditions: empty inputs, timeouts, retries, aborts, large payloads, and race conditions.",
                "depends_on": [],
                "effort": "high",
                "egress_profile": "none",
            },
            {
                "id": "docs-contracts",
                "role": "docs-contracts-checker",
                "prompt": "Verify public exports, types, schemas, CLI flags, and documentation stay in sync.",
                "depends_on": [],
                "effort": "medium",
                "egress_profile": "none",
            },
            {
                "id": "release-gate",
                "role": "release-gatekeeper",
                "prompt": "Issue a clear GO / NO-GO decision with any required hardening fixes ordered by severity.",
                "depends_on": ["diff-audit", "edge-cases", "docs-contracts"],
                "effort": "high",
                "egress_profile": "none",
            },
        ],
    },
    "commerce-ops": {
        "id": "commerce-ops",
        "name": "Commerce Ops Swarm",
        "description": "Parallel orders, returns/refunds, and inventory-sync auditors converge into a financial and operational reconciliation.",
        "category": "operations",
        "default_concurrency": 3,
        "default_egress_profile": "default",
        "workers": [
            {
                "id": "orders-audit",
                "role": "orders-auditor",
                "prompt": "Audit order lifecycle integrity, payment-capture mismatches, and idempotency anomalies.",
                "depends_on": [],
                "effort": "high",
                "egress_profile": "default",
            },
            {
                "id": "returns-refunds",
                "role": "returns-refunds-auditor",
                "prompt": "Audit RMA/return authorizations, refund settlement amounts, and chargeback exposure.",
                "depends_on": [],
                "effort": "high",
                "egress_profile": "default",
            },
            {
                "id": "inventory-sync",
                "role": "inventory-sync-auditor",
                "prompt": "Audit inventory reservations, SKU stock drift, and webhook sync lag.",
                "depends_on": [],
                "effort": "high",
                "egress_profile": "default",
            },
            {
                "id": "reconciliation",
                "role": "commerce-reconciler",
                "prompt": "Cross-reconcile order, returns, and inventory findings into prioritized corrective actions.",
                "depends_on": ["orders-audit", "returns-refunds", "inventory-sync"],
                "effort": "xhigh",
                "egress_profile": "none",
            },
        ],
    },
}


def analyze_coding_dag(workers, max_concurrency=4):
    """Validate a coding worker DAG and compute deterministic execution waves."""
    if not isinstance(workers, list) or not workers:
        raise ValueError("At least one coding worker is required")
    if len(workers) > 32:
        raise ValueError("At most 32 coding workers are supported per swarm")

    order_index: Dict[str, int] = {}
    by_id: Dict[str, Dict[str, Any]] = {}
    for idx, w in enumerate(workers):
        wid = w["id"]
        if wid in by_id:
            raise ValueError('Duplicate coding worker id: "{}"'.format(wid))
        by_id[wid] = w
        order_index[wid] = idx

    dependents: Dict[str, List[str]] = {wid: [] for wid in by_id}
    dependencies: Dict[str, List[str]] = {wid: [] for wid in by_id}
    in_degree: Dict[str, int] = {wid: 0 for wid in by_id}
    edges: List[Dict[str, str]] = []

    for w in workers:
        wid = w["id"]
        seen_deps = []
        for dep in w.get("depends_on") or []:
            if dep == wid:
                raise ValueError('Worker "{}" cannot depend on itself'.format(wid))
            if dep not in by_id:
                raise ValueError(
                    'Worker "{}" depends on unknown worker "{}"'.format(wid, dep)
                )
            if dep not in seen_deps:
                seen_deps.append(dep)
                edges.append(dict(from_worker=dep, to_worker=wid))
                dependents[dep].append(wid)
                dependencies[wid].append(dep)
                in_degree[wid] += 1

    ready = sorted(
        [wid for wid, deg in in_degree.items() if deg == 0],
        key=lambda x: order_index[x],
    )
    waves: List[List[str]] = []
    topo: List[str] = []
    wave_of: Dict[str, int] = {}
    remaining = dict(in_degree)

    while ready:
        wave_idx = len(waves)
        waves.append(ready)
        next_ready: List[str] = []
        for wid in ready:
            topo.append(wid)
            wave_of[wid] = wave_idx
            for child in dependents[wid]:
                remaining[child] -= 1
                if remaining[child] == 0:
                    next_ready.append(child)
        ready = sorted(next_ready, key=lambda x: order_index[x])

    if len(topo) != len(by_id):
        placed = set(topo)
        cyclic = sorted(
            [wid for wid in by_id if wid not in placed], key=lambda x: order_index[x]
        )
        raise ValueError(
            "Cycle detected in coding worker DAG involving: " + ", ".join(cyclic)
        )

    # Longest path (critical path)
    longest: Dict[str, int] = {}
    prev: Dict[str, Optional[str]] = {}
    best_end = topo[0]
    best_len = 0
    for wid in topo:
        best_parent = None
        parent_len = 0
        for dep in dependencies[wid]:
            cand = longest[dep]
            if cand > parent_len or (
                cand == parent_len
                and best_parent is not None
                and order_index[dep] < order_index[best_parent]
            ):
                parent_len = cand
                best_parent = dep
        longest[wid] = parent_len + 1
        prev[wid] = best_parent
        if longest[wid] > best_len:
            best_len = longest[wid]
            best_end = wid

    critical_path: List[str] = []
    cur: Optional[str] = best_end
    while cur is not None:
        critical_path.append(cur)
        cur = prev[cur]
    critical_path.reverse()

    max_width = max((len(wave) for wave in waves), default=0)
    enriched = []
    for w in workers:
        copy = dict(w)
        copy["wave"] = wave_of[w["id"]]
        enriched.append(copy)

    return dict(
        valid=True,
        waves=waves,
        critical_path=critical_path,
        max_width=max_width,
        total_workers=len(enriched),
        edge_count=len(edges),
        recommended_pool_size=max(1, min(int(max_concurrency), max_width or 1)),
        workers=enriched,
    )


def list_coding_presets(base_url=None, api_key=None, live=False):
    """Return built-in coding swarm presets & egress profiles (optionally querying live API)."""
    source = "builtin"
    presets = []
    egress_profiles = dict(EGRESS_PROFILES_INFO)

    if live:
        try:
            cfg = resolve_config(base_url=base_url, api_key=api_key, timeout=5.0)
            if cfg.get("api_key"):
                client = SandboxClient(
                    base_url=cfg["base_url"],
                    api_key=cfg["api_key"],
                    org_id=cfg["org_id"],
                    timeout=5.0,
                )
                remote = client.list_swarm_presets()
                if isinstance(remote, dict) and isinstance(remote.get("presets"), list):
                    presets = remote["presets"]
                    if isinstance(remote.get("egress_profiles"), dict):
                        egress_profiles = remote["egress_profiles"]
                    source = "live"
        except (SandboxApiError, ValueError):
            pass

    if not presets:
        for pid in VALID_CODING_PRESETS:
            entry = CODING_PRESETS[pid]
            dag = analyze_coding_dag(
                entry["workers"], max_concurrency=entry["default_concurrency"]
            )
            presets.append(
                dict(
                    id=entry["id"],
                    name=entry["name"],
                    description=entry["description"],
                    category=entry["category"],
                    default_concurrency=entry["default_concurrency"],
                    default_egress_profile=entry["default_egress_profile"],
                    worker_count=len(entry["workers"]),
                    waves=dag["waves"],
                    critical_path=dag["critical_path"],
                    workers=[
                        dict(
                            id=w["id"],
                            role=w["role"],
                            depends_on=list(w["depends_on"]),
                            effort=w["effort"],
                            egress_profile=w["egress_profile"],
                        )
                        for w in entry["workers"]
                    ],
                )
            )
    return dict(
        source=source,
        count=len(presets),
        presets=presets,
        egress_profiles=egress_profiles,
    )


def _repo_metadata(cwd):
    """Collect workspace/git metadata without requiring Cargo.toml."""
    if (Path(cwd) / "Cargo.toml").is_file():
        ws = discover_workspace(cwd)
        ws["is_rust"] = True
        return ws
    ginfo = git_info(cwd)
    return dict(
        cwd=str(cwd),
        is_rust=False,
        is_workspace=False,
        has_lockfile=False,
        lockfile_hash="sha256:" + hashlib.sha256(str(cwd).encode("utf-8")).hexdigest(),
        packages=[],
        package_count=0,
        git=ginfo,
    )


def validate_inference_config(raw):
    """Validate optional StateSet Sandbox LLM inference gateway configuration.

    Accepts either a shorthand string (``"anthropic"``, ``"openai"``,
    ``"both"``, or comma-separated provider names) or a dict matching
    ``SandboxInferenceSchema`` (``{"anthropic": {"secret_name": ...},
    "openai": {}, "max_output_tokens_per_hour": ...}``). Never holds raw keys.
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip().lower()
        if not text:
            return None
        parts = (
            list(VALID_INFERENCE_PROVIDERS)
            if text == "both"
            else [p.strip() for p in text.split(",") if p.strip()]
        )
        if not parts:
            return None
        out: Dict[str, Any] = {}
        for prov in parts:
            if prov not in VALID_INFERENCE_PROVIDERS:
                raise ValueError(
                    "inference provider must be one of: "
                    + ", ".join(VALID_INFERENCE_PROVIDERS)
                )
            out[prov] = {}
        return out
    if not isinstance(raw, dict):
        raise ValueError("inference must be an object or provider name string")
    allowed_keys = set(VALID_INFERENCE_PROVIDERS) | {"max_output_tokens_per_hour"}
    unknown = set(raw.keys()) - allowed_keys
    if unknown:
        raise ValueError(
            "Unsupported inference field(s): " + ", ".join(sorted(unknown))
        )
    out = {}
    for prov in VALID_INFERENCE_PROVIDERS:
        if prov in raw and raw[prov] is not None:
            cfg = raw[prov]
            if cfg is True:
                out[prov] = {}
            elif isinstance(cfg, dict):
                bad = set(cfg.keys()) - {"secret_name"}
                if bad:
                    raise ValueError(
                        "Unsupported inference.{} field(s): {}".format(
                            prov, ", ".join(sorted(bad))
                        )
                    )
                entry: Dict[str, Any] = {}
                if cfg.get("secret_name") is not None:
                    sname = str(cfg["secret_name"]).strip()
                    if not _INFERENCE_SECRET_RE.fullmatch(sname):
                        raise ValueError(
                            "inference.{}.secret_name must be a valid org secret name".format(
                                prov
                            )
                        )
                    entry["secret_name"] = sname
                out[prov] = entry
            else:
                raise ValueError(
                    "inference.{} must be an object or boolean".format(prov)
                )
    if not any(p in out for p in VALID_INFERENCE_PROVIDERS):
        raise ValueError(
            "inference must name at least one provider: "
            + ", ".join(VALID_INFERENCE_PROVIDERS)
        )
    if raw.get("max_output_tokens_per_hour") is not None:
        cap = int(raw["max_output_tokens_per_hour"])
        if not 1 <= cap <= 1_000_000_000:
            raise ValueError(
                "inference.max_output_tokens_per_hour must be between 1 and 1000000000"
            )
        out["max_output_tokens_per_hour"] = cap
    return out


def validate_code_spec(spec):
    """Validate and normalize a general AI coding swarm specification (read-only)."""
    from . import swarm_builds

    if not isinstance(spec, dict):
        raise ValueError("Coding swarm specification must be an object")
    raw_cwd = spec.get("cwd")
    if not isinstance(raw_cwd, str) or not raw_cwd or "\0" in raw_cwd:
        raise ValueError("cwd must be an existing absolute directory")
    root = Path(raw_cwd).expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise ValueError("cwd must be an existing absolute directory")
    root = root.resolve()
    check_cwd(root)
    cwd = str(root)

    preset = spec.get("preset")
    if preset is not None:
        preset = str(preset).strip()
        if preset not in VALID_CODING_PRESETS:
            raise ValueError(
                "preset must be one of: " + ", ".join(VALID_CODING_PRESETS)
            )

    task = str(spec.get("task") or "").strip()
    if len(task) > 10000:
        raise ValueError("task must be at most 10000 characters")
    focus = str(spec.get("focus") or "").strip()
    if len(focus) > 2000:
        raise ValueError("focus must be at most 2000 characters")

    provider = str(spec.get("provider") or DEFAULT_CODING_PROVIDER).strip()
    if provider not in swarm_builds.VALID_FIX_PROVIDERS:
        raise ValueError(
            "provider must be one of: " + ", ".join(swarm_builds.VALID_FIX_PROVIDERS)
        )
    execution_mode = str(spec.get("execution_mode") or DEFAULT_EXECUTION_MODE).strip()
    if execution_mode not in VALID_EXECUTION_MODES:
        raise ValueError(
            "execution_mode must be one of: " + ", ".join(VALID_EXECUTION_MODES)
        )
    inference = validate_inference_config(spec.get("inference"))
    model = str(spec["model"]).strip() if spec.get("model") else None
    effort = str(spec["effort"]).strip() if spec.get("effort") else None
    if effort is not None and effort not in VALID_EFFORTS:
        raise ValueError("effort must be one of: " + ", ".join(VALID_EFFORTS))
    agent_mode = str(spec["agent_mode"]).strip() if spec.get("agent_mode") else None
    if agent_mode is not None and agent_mode not in VALID_AGENT_MODES:
        raise ValueError("agent_mode must be one of: " + ", ".join(VALID_AGENT_MODES))

    egress_profile = (
        str(spec["egress_profile"]).strip()
        if spec.get("egress_profile")
        else (
            CODING_PRESETS[preset]["default_egress_profile"]
            if preset
            else "package-registries"
        )
    )
    if egress_profile not in VALID_EGRESS_PROFILES:
        raise ValueError(
            "egress_profile must be one of: " + ", ".join(VALID_EGRESS_PROFILES)
        )

    budget_usd = float(spec.get("budget_usd", DEFAULT_CODING_BUDGET_USD))
    if not math.isfinite(budget_usd) or not 0 < budget_usd <= 1000.0:
        raise ValueError("budget_usd must be between 0 and 1000")
    budget_tokens = spec.get("budget_tokens")
    if budget_tokens is not None:
        budget_tokens = int(budget_tokens)
        if not 1 <= budget_tokens <= 1_000_000_000:
            raise ValueError("budget_tokens must be between 1 and 1000000000")

    services = list(spec.get("services") or [])
    if len(services) > 6 or any(s not in VALID_SIDECAR_SERVICES for s in services):
        raise ValueError(
            "services must contain at most 6 entries from: "
            + ", ".join(VALID_SIDECAR_SERVICES)
        )

    wave_gates = [int(g) for g in (spec.get("wave_gates") or [])]
    if any(g < 1 or g > 32 for g in wave_gates):
        raise ValueError("wave_gates entries must be between 1 and 32")
    require_wave_approval = bool(spec.get("require_wave_approval", False))

    default_verify_command = str(spec.get("verify_command") or "").strip() or None
    if default_verify_command and any(
        ch in default_verify_command for ch in ("\0", "\n", "\r")
    ):
        raise ValueError("verify_command must be a single line")
    default_max_fix_attempts = int(spec.get("max_fix_attempts", 2))
    if not 0 <= default_max_fix_attempts <= 5:
        raise ValueError("max_fix_attempts must be between 0 and 5")
    default_require_verification = bool(
        spec.get("require_verification", bool(default_verify_command))
    )

    ws = _repo_metadata(cwd)
    default_template = _PROVIDER_TEMPLATES.get(provider) or "base"
    resources = swarm_builds._validate_resource_fields(
        dict(
            spec,
            template=spec.get("template") or default_template,
            # Managed Swarm CSI forks provision 10Gi PVCs by default on PD-CSI;
            # a 20Gi base snapshot cannot be restored into a smaller 10Gi PVC.
            workspace_size=spec.get("workspace_size") or "10Gi",
        )
    )

    # Normalize coding workers from explicit workers, preset, roles shorthand, or single task
    raw_workers = spec.get("workers")
    normalized_workers: List[Dict[str, Any]] = []
    custom_workers_supplied = False

    if raw_workers is not None:
        if not isinstance(raw_workers, list) or not raw_workers:
            raise ValueError("workers must be a nonempty list")
        custom_workers_supplied = True
        for idx, item in enumerate(raw_workers):
            if not isinstance(item, dict):
                raise ValueError("worker[{}] must be an object".format(idx))
            wid = str(item.get("id") or "").strip()
            if not wid or not _WORKER_ID_RE.fullmatch(wid):
                raise ValueError("Invalid coding worker id: " + repr(wid))
            role = str(item.get("role") or "coding-agent").strip()[:128]
            prompt = str(item.get("prompt") or "").strip()
            if not prompt:
                raise ValueError('Worker "{}" requires a nonempty prompt'.format(wid))
            if len(prompt) > 100000:
                raise ValueError('Worker "{}" prompt exceeds 100000 chars'.format(wid))
            w_provider = str(item.get("provider") or provider).strip()
            if w_provider not in swarm_builds.VALID_FIX_PROVIDERS:
                raise ValueError(
                    'Worker "{}" has invalid provider: {}'.format(wid, w_provider)
                )
            w_effort = str(item["effort"]).strip() if item.get("effort") else effort
            if w_effort is not None and w_effort not in VALID_EFFORTS:
                raise ValueError(
                    'Worker "{}" has invalid effort: {}'.format(wid, w_effort)
                )
            w_mode = str(item["mode"]).strip() if item.get("mode") else agent_mode
            if w_mode is not None and w_mode not in VALID_AGENT_MODES:
                raise ValueError('Worker "{}" has invalid mode: {}'.format(wid, w_mode))
            w_egress = (
                str(item["egress_profile"]).strip()
                if item.get("egress_profile")
                else egress_profile
            )
            if w_egress not in VALID_EGRESS_PROFILES:
                raise ValueError(
                    'Worker "{}" has invalid egress_profile: {}'.format(wid, w_egress)
                )
            w_verify = (
                str(item.get("verify_command") or "").strip() or default_verify_command
            )
            if w_verify and any(ch in w_verify for ch in ("\0", "\n", "\r")):
                raise ValueError(
                    'Worker "{}" verify_command must be a single line'.format(wid)
                )
            w_fix_attempts = int(item.get("max_fix_attempts", default_max_fix_attempts))
            if not 0 <= w_fix_attempts <= 5:
                raise ValueError(
                    'Worker "{}" max_fix_attempts must be 0..5'.format(wid)
                )
            w_timeout = int(item.get("timeout_seconds", resources["timeout_seconds"]))
            if not 10 <= w_timeout <= 86400:
                raise ValueError(
                    'Worker "{}" timeout_seconds must be 10..86400'.format(wid)
                )
            w_entry: Dict[str, Any] = dict(
                id=wid,
                name="{} ({})".format(role, w_provider)[:128],
                role=role,
                prompt=prompt,
                depends_on=[
                    str(d).strip()
                    for d in (item.get("depends_on") or [])
                    if str(d).strip()
                ],
                provider=w_provider,
                egress_profile=w_egress,
                timeout_seconds=w_timeout,
                command=[w_provider, role],
                continue_on_failure=bool(item.get("continue_on_failure", False)),
            )
            if item.get("system_prompt"):
                w_entry["system_prompt"] = str(item["system_prompt"])[:50000]
            if item.get("model") or model:
                w_entry["model"] = str(item.get("model") or model).strip()
            if w_effort:
                w_entry["effort"] = w_effort
            if w_mode:
                w_entry["mode"] = w_mode
            if w_verify:
                w_entry["verify_command"] = w_verify
                w_entry["max_fix_attempts"] = w_fix_attempts
                w_entry["require_verification"] = bool(
                    item.get("require_verification", default_require_verification)
                )
            normalized_workers.append(w_entry)
    elif preset:
        preset_def = CODING_PRESETS[preset]
        for tpl_w in preset_def["workers"]:
            w_prompt = tpl_w["prompt"]
            if task:
                w_prompt = "Task: {}\n\n{}".format(task, w_prompt)
            if focus:
                w_prompt += "\nFocus area: " + focus
            w_entry = dict(
                id=tpl_w["id"],
                name="{} ({})".format(tpl_w["role"], provider)[:128],
                role=tpl_w["role"],
                prompt=w_prompt,
                depends_on=list(tpl_w["depends_on"]),
                provider=provider,
                effort=effort or tpl_w["effort"],
                egress_profile=spec.get("egress_profile") or tpl_w["egress_profile"],
                timeout_seconds=resources["timeout_seconds"],
                command=[provider, tpl_w["role"]],
            )
            if model:
                w_entry["model"] = model
            if agent_mode:
                w_entry["mode"] = agent_mode
            if default_verify_command:
                w_entry["verify_command"] = default_verify_command
                w_entry["max_fix_attempts"] = default_max_fix_attempts
                w_entry["require_verification"] = default_require_verification
            normalized_workers.append(w_entry)
    elif spec.get("subtasks"):
        subtasks = [
            str(s).strip() for s in (spec.get("subtasks") or []) if str(s).strip()
        ]
        if not subtasks:
            raise ValueError("subtasks must contain at least one nonempty task")
        if len(subtasks) > 32:
            raise ValueError("At most 32 subtasks are supported per coding swarm")
        for idx, sub in enumerate(subtasks):
            wid = "task-{}".format(idx + 1)
            full_prompt = sub
            if task:
                full_prompt = "Overall goal: {}\n\nAssigned subtask: {}".format(
                    task, sub
                )
            if focus:
                full_prompt += "\nFocus area: " + focus
            w_entry = dict(
                id=wid,
                name="task-{} ({})".format(idx + 1, provider)[:128],
                role="coding-agent",
                prompt=full_prompt,
                depends_on=[],
                provider=provider,
                egress_profile=egress_profile,
                timeout_seconds=resources["timeout_seconds"],
                command=[provider, "task-{}".format(idx + 1)],
            )
            if model:
                w_entry["model"] = model
            if effort:
                w_entry["effort"] = effort
            if agent_mode:
                w_entry["mode"] = agent_mode
            if default_verify_command:
                w_entry["verify_command"] = default_verify_command
                w_entry["max_fix_attempts"] = default_max_fix_attempts
                w_entry["require_verification"] = default_require_verification
            normalized_workers.append(w_entry)
    elif task:
        roles = [str(r).strip() for r in (spec.get("roles") or []) if str(r).strip()]
        if roles:
            for idx, role in enumerate(roles[:16]):
                slug = re.sub(r"[^A-Za-z0-9._-]+", "-", role.lower()).strip("-") or (
                    "agent-" + str(idx + 1)
                )
                wid = slug[:56]
                if any(w["id"] == wid for w in normalized_workers):
                    wid = "{}-{}".format(slug[:50], idx + 1)
                w_entry = dict(
                    id=wid,
                    name="{} ({})".format(role, provider)[:128],
                    role=role,
                    prompt="Role: {}\nTask: {}".format(role, task),
                    depends_on=[],
                    provider=provider,
                    egress_profile=egress_profile,
                    timeout_seconds=resources["timeout_seconds"],
                    command=[provider, role],
                )
                if model:
                    w_entry["model"] = model
                if effort:
                    w_entry["effort"] = effort
                if agent_mode:
                    w_entry["mode"] = agent_mode
                if default_verify_command:
                    w_entry["verify_command"] = default_verify_command
                    w_entry["max_fix_attempts"] = default_max_fix_attempts
                    w_entry["require_verification"] = default_require_verification
                normalized_workers.append(w_entry)
        else:
            w_entry = dict(
                id="coder-1",
                name="coding-agent ({})".format(provider)[:128],
                role="coding-agent",
                prompt=task + ("\nFocus area: " + focus if focus else ""),
                depends_on=[],
                provider=provider,
                egress_profile=egress_profile,
                timeout_seconds=resources["timeout_seconds"],
                command=[provider, "coding-agent"],
            )
            if model:
                w_entry["model"] = model
            if effort:
                w_entry["effort"] = effort
            if agent_mode:
                w_entry["mode"] = agent_mode
            if default_verify_command:
                w_entry["verify_command"] = default_verify_command
                w_entry["max_fix_attempts"] = default_max_fix_attempts
                w_entry["require_verification"] = default_require_verification
            normalized_workers.append(w_entry)
    else:
        raise ValueError("Coding swarm requires preset, workers, or task")

    dag = analyze_coding_dag(
        normalized_workers, max_concurrency=resources["max_workers"]
    )

    # Closed-loop Cloud Rust Build Verification config
    raw_auto_rust = spec.get("auto_verify_rust", False)
    if isinstance(raw_auto_rust, str) and raw_auto_rust.lower() == "auto":
        rust_cwd_candidate = str(
            Path(spec.get("rust_cwd") or cwd).expanduser().resolve()
        )
        auto_verify_rust = (Path(rust_cwd_candidate) / "Cargo.toml").is_file()
    else:
        auto_verify_rust = bool(raw_auto_rust)

    rust_verify_config = None
    if auto_verify_rust:
        rust_root = Path(spec.get("rust_cwd") or cwd).expanduser()
        if not rust_root.is_absolute() or not rust_root.is_dir():
            raise ValueError("rust_cwd must be an existing absolute directory")
        rust_root = rust_root.resolve()
        check_cwd(rust_root)
        if not (rust_root / "Cargo.toml").is_file():
            raise ValueError(
                "auto_verify_rust requires a Cargo.toml in " + str(rust_root)
            )
        rust_action = str(spec.get("rust_action") or "verify")
        if rust_action not in VALID_ACTIONS or rust_action == "custom":
            raise ValueError(
                "rust_action must be one of: check, clippy, test, build, verify"
            )
        rust_test_runner = str(spec.get("rust_test_runner") or "auto")
        if rust_test_runner not in VALID_TEST_RUNNERS:
            raise ValueError(
                "rust_test_runner must be one of: " + ", ".join(VALID_TEST_RUNNERS)
            )
        rust_sccache = str(spec.get("rust_sccache") or "off")
        if rust_sccache not in swarm_builds.VALID_SCCACHE_MODES:
            raise ValueError(
                "rust_sccache must be one of: "
                + ", ".join(swarm_builds.VALID_SCCACHE_MODES)
            )
        rust_cache_mode = str(spec.get("rust_cache_mode") or "auto")
        if rust_cache_mode not in swarm_builds.VALID_CACHE_MODES:
            raise ValueError(
                "rust_cache_mode must be one of: "
                + ", ".join(swarm_builds.VALID_CACHE_MODES)
            )
        rust_verify_strategy = str(
            spec.get("rust_verify_strategy") or "combined"
        ).strip()
        if rust_verify_strategy not in VALID_RUST_VERIFY_STRATEGIES:
            raise ValueError(
                "rust_verify_strategy must be one of: "
                + ", ".join(VALID_RUST_VERIFY_STRATEGIES)
            )
        rust_verify_config = dict(
            cwd=str(rust_root),
            action=rust_action,
            packages=list(spec.get("rust_packages") or []) or None,
            max_workers=max(1, min(16, int(spec.get("rust_max_workers", 4)))),
            test_runner=rust_test_runner,
            sccache=rust_sccache,
            cache_mode=rust_cache_mode,
            strategy=rust_verify_strategy,
            cpus=str(spec.get("rust_cpus") or swarm_builds.DEFAULT_CPUS),
            memory=str(spec.get("rust_memory") or swarm_builds.DEFAULT_MEMORY),
            timeout_seconds=int(
                spec.get("rust_timeout_seconds", resources["timeout_seconds"])
            ),
            require_rust_verification=bool(spec.get("require_rust_verification", True)),
            verify_without_patches=bool(spec.get("verify_without_patches", False)),
        )
        # Validate build spec shape offline now so invalid packages/cpus fail early
        swarm_builds.validate_build_spec(
            dict(
                cwd=rust_verify_config["cwd"],
                action=rust_verify_config["action"],
                packages=rust_verify_config["packages"],
                max_workers=rust_verify_config["max_workers"],
                test_runner=rust_verify_config["test_runner"],
                sccache=rust_verify_config["sccache"],
                cache_mode=rust_verify_config["cache_mode"],
                cpus=rust_verify_config["cpus"],
                memory=rust_verify_config["memory"],
                timeout_seconds=rust_verify_config["timeout_seconds"],
                base_url=spec.get("base_url"),
            )
        )

    base_url = None
    if spec.get("base_url") is not None:
        base_url = normalize_base_url(spec["base_url"])

    default_name = (
        "code-{}-{}".format(preset, root.name) if preset else "code-" + root.name
    )
    name = str(spec.get("name") or default_name).strip()[:128] or default_name
    parent_swarm_id = str(spec.get("parent_swarm_id") or "").strip()
    if parent_swarm_id:
        validate_handle(parent_swarm_id)

    return dict(
        name=name,
        cwd=cwd,
        preset=preset,
        task=task or ("Run {} swarm on {}".format(preset, root.name) if preset else ""),
        focus=focus,
        provider=provider,
        execution_mode=execution_mode,
        inference=inference,
        model=model,
        effort=effort,
        agent_mode=agent_mode,
        egress_profile=egress_profile,
        budget_usd=budget_usd,
        budget_tokens=budget_tokens,
        services=services,
        wave_gates=wave_gates,
        require_wave_approval=require_wave_approval,
        collect_git_patches=bool(spec.get("collect_git_patches", True)),
        keep_sandboxes=bool(spec.get("keep_sandboxes", False)),
        verify_command=default_verify_command,
        max_fix_attempts=default_max_fix_attempts,
        require_verification=default_require_verification,
        custom_workers_supplied=custom_workers_supplied,
        auto_verify_rust=auto_verify_rust,
        rust_verify=rust_verify_config,
        track_source=bool(spec.get("track_source", True)),
        parent_swarm_id=parent_swarm_id,
        base_url=base_url,
        workspace=ws,
        dag=dag,
        **resources,
    )


def plan_coding_swarm(spec):
    """Read-only offline planner for a coding agent swarm + optional Cloud Rust verification."""
    from . import swarm_builds

    validated = validate_code_spec(spec)
    dag = validated["dag"]
    ws = validated["workspace"]
    vcpus_each = swarm_builds._parse_cpu_count(validated["cpus"])
    pool_size = dag["recommended_pool_size"]

    rust_plan = None
    if validated["auto_verify_rust"] and validated["rust_verify"]:
        rv = validated["rust_verify"]
        rust_plan = swarm_builds.plan_swarm(
            dict(
                cwd=rv["cwd"],
                action=rv["action"],
                packages=rv["packages"],
                max_workers=rv["max_workers"],
                test_runner=rv["test_runner"],
                sccache=rv["sccache"],
                cache_mode=rv["cache_mode"],
                cpus=rv["cpus"],
                memory=rv["memory"],
                timeout_seconds=rv["timeout_seconds"],
            )
        )

    return dict(
        valid=True,
        mode="code",
        name=validated["name"],
        cwd=validated["cwd"],
        preset=validated["preset"],
        task=validated["task"],
        provider=validated["provider"],
        execution_mode=validated["execution_mode"],
        inference=validated.get("inference"),
        egress_profile=validated["egress_profile"],
        budget=dict(
            max_usd=validated["budget_usd"],
            **(
                dict(max_tokens=validated["budget_tokens"])
                if validated["budget_tokens"] is not None
                else {}
            ),
        ),
        collect_git_patches=validated["collect_git_patches"],
        require_wave_approval=validated["require_wave_approval"],
        wave_gates=validated["wave_gates"],
        auto_verify_rust=validated["auto_verify_rust"],
        rust_verification_plan=rust_plan,
        workspace=dict(
            is_rust=ws.get("is_rust", False),
            package_count=ws.get("package_count", 0),
            git=ws.get("git") or {},
        ),
        cloud_sizing=dict(
            cpus_per_worker=validated["cpus"],
            memory_per_worker=validated["memory"],
            max_workers=validated["max_workers"],
            recommended_pool_size=pool_size,
            peak_cloud_vcpus=pool_size * vcpus_each,
            local_cpu_slots_reserved=0,
            local_memory_gb_reserved=0,
        ),
        waves=dag["waves"],
        critical_path=dag["critical_path"],
        max_width=dag["max_width"],
        total_workers=dag["total_workers"],
        workers=[
            dict(
                id=w["id"],
                role=w["role"],
                provider=w["provider"],
                wave=w["wave"],
                depends_on=w["depends_on"],
                egress_profile=w["egress_profile"],
                verify_command=w.get("verify_command"),
            )
            for w in dag["workers"]
        ],
    )


def create_code_swarm(store, spec):
    """Persist a validated ``mode='code'`` AI coding swarm record without spawning yet."""
    if os.environ.get("AGENT_BUILDS_JOB_ID"):
        raise ValueError(
            "Already inside a queued Buildr job; nested submissions are not allowed"
        )
    validated = validate_code_spec(spec)
    ws = validated["workspace"]
    src = (
        dict(submitted=capture_source(validated["cwd"]))
        if validated["track_source"]
        else {}
    )
    return store.create_swarm(
        name=validated["name"],
        mode="code",
        cwd=validated["cwd"],
        definition=validated,
        workers=validated["dag"]["workers"],
        repo_url=(ws.get("git") or {}).get("remote_url") or "",
        lockfile_hash=ws["lockfile_hash"],
        source=src,
        parent_swarm_id=validated["parent_swarm_id"],
        accounting=dict(
            provider=validated["provider"],
            execution_mode=validated["execution_mode"],
            inference_providers=[
                p
                for p in VALID_INFERENCE_PROVIDERS
                if isinstance(validated.get("inference"), dict)
                and p in validated["inference"]
            ],
            preset=validated["preset"],
            auto_verify_rust=validated["auto_verify_rust"],
        ),
    )


def validate_verify_spec(store, spec):
    """Validate a Cloud Rust Build verification spec for patches from a coding/fix swarm."""
    from . import swarm_builds

    if not isinstance(spec, dict):
        raise ValueError("Patch verification specification must be an object")

    parent_swarm_id = spec.get("swarm_id") or spec.get("from_swarm_id")
    parent = None
    patch_files: List[str] = []
    worker_filter = set(spec.get("worker_ids") or [])

    if parent_swarm_id:
        validate_handle(parent_swarm_id)
        parent = store.get_swarm(parent_swarm_id)
        cwd = str(Path(spec.get("cwd") or parent["cwd"]).expanduser().resolve())
        for entry in parent.get("patches") or []:
            if worker_filter and entry.get("worker_id") not in worker_filter:
                continue
            local_path = entry.get("local_path")
            if local_path and Path(local_path).is_file():
                patch_files.append(str(Path(local_path).resolve()))
    else:
        raw_cwd = spec.get("cwd")
        if not isinstance(raw_cwd, str) or not raw_cwd or "\0" in raw_cwd:
            raise ValueError("Either swarm_id or an existing absolute cwd is required")
        cwd = str(Path(raw_cwd).expanduser().resolve())

    for extra in spec.get("patch_files") or []:
        p = Path(str(extra)).expanduser()
        if not p.is_absolute():
            p = Path(cwd) / p
        p = p.resolve()
        if not p.is_file():
            raise ValueError("Patch file does not exist: " + str(extra))
        if str(p) not in patch_files:
            patch_files.append(str(p))

    if not patch_files and not spec.get("allow_empty_patches"):
        if parent_swarm_id:
            raise ValueError(
                "Swarm {} has no collected patch files to verify (pass allow_empty_patches=True to build workspace as-is)".format(
                    parent_swarm_id
                )
            )
        raise ValueError("At least one patch file or swarm_id with patches is required")

    build_spec: Dict[str, Any] = dict(
        cwd=cwd,
        name=spec.get("name")
        or (
            "rust-verify-" + parent_swarm_id
            if parent_swarm_id
            else "rust-verify-" + Path(cwd).name
        ),
        action=spec.get("action") or "verify",
        max_workers=spec.get("max_workers", 4),
        shard_by=spec.get("shard_by", "auto"),
        release=bool(spec.get("release", False)),
        cpus=spec.get("cpus", swarm_builds.DEFAULT_CPUS),
        memory=spec.get("memory", swarm_builds.DEFAULT_MEMORY),
        workspace_size=spec.get("workspace_size", swarm_builds.DEFAULT_WORKSPACE_SIZE),
        timeout_seconds=spec.get(
            "timeout_seconds", swarm_builds.DEFAULT_TIMEOUT_SECONDS
        ),
        template=spec.get("template", swarm_builds.DEFAULT_TEMPLATE),
        cache_mode=spec.get("cache_mode", "auto"),
        sync_mode=spec.get("sync_mode", "auto"),
        test_runner=spec.get("test_runner", "auto"),
        sccache=spec.get("sccache", "off"),
        warm_cache=bool(spec.get("warm_cache", True)),
        keep_sandboxes=bool(spec.get("keep_sandboxes", False)),
        track_source=bool(spec.get("track_source", True)),
        patch_files=patch_files,
        parent_swarm_id=parent_swarm_id or "",
    )
    for opt in (
        "packages",
        "cargo_args",
        "artifacts",
        "artifact_dir",
        "ephemeral_storage",
        "image",
        "region",
        "isolation",
        "env",
        "base_url",
    ):
        if spec.get(opt) is not None:
            build_spec[opt] = spec[opt]

    return swarm_builds.validate_build_spec(build_spec)


def create_verify_swarm(store, spec):
    """Persist a patch-verified Cloud Rust Build Swarm (``mode='build'`` with ``patch_files``)."""
    from . import swarm_builds

    validated = validate_verify_spec(store, spec)
    ws = validated["workspace"]
    src = (
        dict(submitted=capture_source(validated["cwd"]))
        if validated["track_source"]
        else {}
    )
    return store.create_swarm(
        name=validated["name"],
        mode="build",
        cwd=validated["cwd"],
        definition=validated,
        workers=validated["dag"]["workers"],
        repo_url=ws["git"].get("remote_url") or "",
        lockfile_hash=ws["lockfile_hash"],
        source=src,
        parent_swarm_id=validated.get("parent_swarm_id") or "",
    )


def validate_fleet_spec(spec):
    """Validate a multi-repo coding + Cloud Rust build fleet specification."""
    from . import swarm_builds

    if not isinstance(spec, dict):
        raise ValueError("Fleet specification must be an object")
    raw_repos = spec.get("repos")
    if not isinstance(raw_repos, list) or not 1 <= len(raw_repos) <= 16:
        raise ValueError("Fleet requires between 1 and 16 repo entries in repos")

    max_parallel = int(spec.get("max_parallel_repos", DEFAULT_FLEET_MAX_PARALLEL))
    if not 1 <= max_parallel <= 8:
        raise ValueError("max_parallel_repos must be between 1 and 8")

    fleet_budget_usd = spec.get("fleet_budget_usd")
    if fleet_budget_usd is not None:
        fleet_budget_usd = float(fleet_budget_usd)
        if not math.isfinite(fleet_budget_usd) or not 0 < fleet_budget_usd <= 5000.0:
            raise ValueError("fleet_budget_usd must be between 0 and 5000")

    base_url = None
    if spec.get("base_url") is not None:
        base_url = normalize_base_url(spec["base_url"])

    shared_defaults = {
        k: spec[k]
        for k in (
            "preset",
            "task",
            "focus",
            "provider",
            "execution_mode",
            "inference",
            "model",
            "effort",
            "agent_mode",
            "egress_profile",
            "budget_usd",
            "verify_command",
            "max_fix_attempts",
            "require_verification",
            "require_wave_approval",
            "collect_git_patches",
            "rust_action",
            "rust_packages",
            "rust_test_runner",
            "rust_sccache",
            "rust_cache_mode",
            "rust_max_workers",
            "rust_cpus",
            "rust_memory",
            "action",
            "test_runner",
            "sccache",
            "cache_mode",
            "cpus",
            "memory",
            "max_workers",
            "timeout_seconds",
            "image",
            "template",
            "region",
            "isolation",
            "keep_sandboxes",
        )
        if spec.get(k) is not None
    }
    if base_url is not None:
        shared_defaults["base_url"] = base_url

    repos: List[Dict[str, Any]] = []
    seen_ids = set()
    total_coding_budget = 0.0

    for idx, item in enumerate(raw_repos):
        if isinstance(item, str):
            item = dict(cwd=item)
        if not isinstance(item, dict):
            raise ValueError("repos[{}] must be an object or path string".format(idx))
        raw_cwd = item.get("cwd")
        if not isinstance(raw_cwd, str) or not raw_cwd or "\0" in raw_cwd:
            raise ValueError(
                "repos[{}].cwd must be an existing absolute directory".format(idx)
            )
        root = Path(raw_cwd).expanduser()
        if not root.is_absolute() or not root.is_dir():
            raise ValueError(
                "repos[{}].cwd must be an existing absolute directory".format(idx)
            )
        root = root.resolve()
        check_cwd(root)
        cwd = str(root)
        is_rust = (root / "Cargo.toml").is_file()

        merged = dict(shared_defaults)
        merged.update({k: v for k, v in item.items() if v is not None})
        merged["cwd"] = cwd

        has_coding_intent = bool(
            merged.get("preset") or merged.get("task") or merged.get("workers")
        )
        raw_kind = item.get("kind") or spec.get("kind")
        if raw_kind:
            kind = str(raw_kind).strip().lower()
        elif has_coding_intent and is_rust:
            kind = "code+rust"
        elif has_coding_intent:
            kind = "code"
        elif is_rust:
            kind = "build"
        else:
            raise ValueError(
                "repos[{}] ({}) has no Cargo.toml and no coding task/preset/workers".format(
                    idx, cwd
                )
            )
        if kind not in VALID_FLEET_KINDS:
            raise ValueError(
                "repos[{}].kind must be one of: {}".format(
                    idx, ", ".join(VALID_FLEET_KINDS)
                )
            )

        raw_slug = str(item.get("id") or root.name).strip()
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_slug).strip("-") or (
            "repo-" + str(idx + 1)
        )
        slug = slug[:56]
        if slug in seen_ids:
            slug = "{}-{}".format(slug[:50], idx + 1)
        if not _REPO_SLUG_RE.fullmatch(slug):
            slug = "repo-" + str(idx + 1)
        seen_ids.add(slug)

        if kind in ("code", "code+rust"):
            child_spec = {
                k: v
                for k, v in merged.items()
                if k
                not in ("id", "kind", "action", "test_runner", "sccache", "cache_mode")
            }
            if kind == "code+rust":
                child_spec["auto_verify_rust"] = True
                if merged.get("action") and "rust_action" not in child_spec:
                    child_spec["rust_action"] = merged["action"]
                if merged.get("test_runner") and "rust_test_runner" not in child_spec:
                    child_spec["rust_test_runner"] = merged["test_runner"]
                if merged.get("sccache") and "rust_sccache" not in child_spec:
                    child_spec["rust_sccache"] = merged["sccache"]
                if merged.get("cache_mode") and "rust_cache_mode" not in child_spec:
                    child_spec["rust_cache_mode"] = merged["cache_mode"]
            else:
                child_spec["auto_verify_rust"] = False
            validated_child = validate_code_spec(child_spec)
            total_coding_budget += float(validated_child["budget_usd"])
            repos.append(
                dict(
                    id=slug,
                    cwd=cwd,
                    kind=kind,
                    child_spec=child_spec,
                    summary=dict(
                        preset=validated_child["preset"],
                        provider=validated_child["provider"],
                        workers=validated_child["dag"]["total_workers"],
                        budget_usd=validated_child["budget_usd"],
                        auto_verify_rust=validated_child["auto_verify_rust"],
                    ),
                )
            )
        else:
            build_spec = {
                k: v
                for k, v in merged.items()
                if k
                in (
                    "cwd",
                    "name",
                    "action",
                    "packages",
                    "max_workers",
                    "shard_by",
                    "release",
                    "cargo_args",
                    "workers",
                    "artifacts",
                    "artifact_dir",
                    "cpus",
                    "memory",
                    "ephemeral_storage",
                    "workspace_size",
                    "timeout_seconds",
                    "template",
                    "image",
                    "cache_mode",
                    "sync_mode",
                    "test_runner",
                    "sccache",
                    "region",
                    "isolation",
                    "env",
                    "keep_sandboxes",
                    "warm_cache",
                    "base_url",
                )
            }
            if merged.get("rust_action") and "action" not in build_spec:
                build_spec["action"] = merged["rust_action"]
            if merged.get("rust_test_runner") and "test_runner" not in build_spec:
                build_spec["test_runner"] = merged["rust_test_runner"]
            if merged.get("rust_sccache") and "sccache" not in build_spec:
                build_spec["sccache"] = merged["rust_sccache"]
            if merged.get("rust_packages") and "packages" not in build_spec:
                build_spec["packages"] = merged["rust_packages"]
            validated_build = swarm_builds.validate_build_spec(build_spec)
            repos.append(
                dict(
                    id=slug,
                    cwd=cwd,
                    kind="build",
                    child_spec=build_spec,
                    summary=dict(
                        action=validated_build["action"],
                        workers=validated_build["dag"]["total_workers"],
                    ),
                )
            )

    if fleet_budget_usd is not None and total_coding_budget > fleet_budget_usd + 1e-6:
        raise ValueError(
            "Combined repo coding budgets (${:.2f}) exceed fleet_budget_usd (${:.2f})".format(
                total_coding_budget, fleet_budget_usd
            )
        )

    name = (
        str(spec.get("name") or "fleet-{}repos".format(len(repos))).strip()[:128]
        or "fleet"
    )
    return dict(
        name=name,
        cwd=repos[0]["cwd"],
        max_parallel_repos=max_parallel,
        fleet_budget_usd=fleet_budget_usd,
        total_coding_budget_usd=round(total_coding_budget, 4),
        base_url=base_url,
        repos=repos,
        cpus=str(spec.get("cpus") or swarm_builds.DEFAULT_CPUS),
        memory=str(spec.get("memory") or swarm_builds.DEFAULT_MEMORY),
    )


def create_fleet_swarm(store, spec):
    """Persist a multi-repo fleet swarm (``mode='fleet'``) without spawning yet."""
    if os.environ.get("AGENT_BUILDS_JOB_ID"):
        raise ValueError(
            "Already inside a queued Buildr job; nested submissions are not allowed"
        )
    validated = validate_fleet_spec(spec)
    workers = [
        dict(
            id=r["id"],
            name="{} [{}]".format(r["id"], r["kind"])[:128],
            package=r["kind"],
            packages=[r["cwd"]],
            command=[r["kind"], r["cwd"]],
            depends_on=[],
            wave=0,
        )
        for r in validated["repos"]
    ]
    return store.create_swarm(
        name=validated["name"],
        mode="fleet",
        cwd=validated["cwd"],
        definition=validated,
        workers=workers,
        accounting=dict(
            fleet_repos=len(validated["repos"]),
            max_parallel_repos=validated["max_parallel_repos"],
            fleet_budget_usd=validated["fleet_budget_usd"],
            children={},
        ),
    )


# ---------------------------------------------------------------------------
# Controller Execution Bodies for mode='code' and mode='fleet'
# ---------------------------------------------------------------------------


def prepare_managed_base_sandbox(store, client, swarm_id, definition):
    """Upload dirty/local workspace to a durable base sandbox for CSI forking.

    Returns ``(base_sandbox_id, use_remote_repo, resolved_image, notes)``.
    """
    from . import swarm_builds

    ws = definition["workspace"]
    repo_url = (ws.get("git") or {}).get("remote_url") or ""
    dirty = (ws.get("git") or {}).get("dirty")
    session_id = swarm_builds.swarm_session_id(swarm_id)
    notes: List[str] = []

    resolved_image = definition.get("image")
    if not resolved_image and definition.get("template"):
        try:
            tpl = client.get_template(definition["template"])
            tpl_img = (tpl.get("config") or {}).get("image")
            if isinstance(tpl_img, str) and tpl_img.strip():
                resolved_image = tpl_img.strip()
        except SandboxApiError:
            pass

    use_remote_repo = bool(repo_url and dirty is False)
    base_sandbox_id = None
    sync_mode_used = "remote_repo" if use_remote_repo else "pending"
    sync_bytes_used = 0
    if not use_remote_repo:
        try:
            sb_resp = client.create_sandbox(
                swarm_builds._sandbox_create_payload(
                    definition, durable=True, session_id=session_id
                ),
                idempotency_key="buildr-base-" + swarm_id,
            )
            base_sandbox_id = sb_resp.get("sandbox_id") or sb_resp.get("id")
            if not base_sandbox_id:
                raise SandboxApiError(
                    "Base sandbox create returned no sandbox_id",
                    code="INVALID_RESPONSE",
                )
            if str(sb_resp.get("status") or "").lower() != "running":
                client.wait_for_sandbox(
                    base_sandbox_id,
                    cancel_check=lambda: store.is_cancel_requested(swarm_id),
                )
            sync_info = swarm_builds._sync_workspace_into_sandbox(
                client, base_sandbox_id, definition["cwd"], sync_mode="archive"
            )
            sync_mode_used = str(sync_info.get("sync_mode") or "archive")
            sync_bytes_used = int(sync_info.get("uploaded_bytes") or 0)
            init_git = "\n".join(
                [
                    "set -euo pipefail",
                    "cd /workspace",
                    "if [ ! -d .git ]; then",
                    "  git init -q",
                    '  git config user.email "buildr-swarm@local"',
                    '  git config user.name "Buildr Swarm"',
                    "  git add -A",
                    '  git commit -q -m "buildr baseline" --allow-empty',
                    "fi",
                ]
            )
            client.execute(
                base_sandbox_id,
                encode_shell_script(init_git),
                working_dir="/workspace",
                timeout_ms=60000,
            )
        except SandboxApiError as base_err:
            if base_sandbox_id:
                try:
                    client.stop_sandbox(base_sandbox_id)
                except SandboxApiError:
                    pass
                base_sandbox_id = None
            if repo_url and base_err.code in (
                "FEATURE_DISABLED",
                "VALIDATION_ERROR",
                "INVALID_REQUEST",
            ):
                notes.append(
                    "Durable base sandbox unavailable ({}); falling back to remote repo_url (uncommitted local edits not included)".format(
                        base_err.code
                    )
                )
                use_remote_repo = True
                sync_mode_used = "remote_repo"
                sync_bytes_used = 0
            else:
                raise

    try:
        cur_row = store.get_swarm(swarm_id)
        cur_acc = dict(cur_row.get("accounting") or {})
        if sync_mode_used != "pending":
            cur_acc["sync_mode"] = sync_mode_used
            cur_acc["sync_bytes"] = sync_bytes_used
            store.update_swarm(swarm_id, accounting=cur_acc)
    except ValueError:
        pass

    return base_sandbox_id, use_remote_repo, resolved_image, notes


# ---------------------------------------------------------------------------
# Direct Cloud Sandbox Coding Engine (execution_mode='direct')
# ---------------------------------------------------------------------------
# Constant shell-injection-safe launcher scripts matching StateSet Sandbox's
# multi-harness-recipe.ts. Prompts and system instructions always reach the
# CLI via staged base64-uploaded files under $run_dir, never shell interpolation.

_DIRECT_PROVIDER_LAUNCHERS: Dict[str, str] = {
    "agy": "\n".join(
        [
            "set -u",
            'workdir="$(pwd)"',
            'run_dir="$workdir/$STATESET_AGENT_RUN_REL"',
            'mkdir -p "$run_dir"',
            'prompt_file="$run_dir/prompt.md"',
            'set -- --output-format stream-json --mode "${AGY_MODE:-auto}" --dangerously-skip-permissions',
            'if [ -n "${AGY_MODEL:-}" ]; then set -- "$@" --model "$AGY_MODEL"; fi',
            'if [ -n "${AGY_EFFORT:-}" ]; then set -- "$@" --effort "$AGY_EFFORT"; fi',
            'if [ -f "$run_dir/started" ]; then set -- "$@" --continue; fi',
            ': > "$run_dir/started"',
            'agy "$@" --print="$(cat "$prompt_file")"',
            "status=$?",
            'printf "%s\\n" "$status" > "$run_dir/exit_code"',
            'exit "$status"',
        ]
    ),
    "claude-code": "\n".join(
        [
            "set -u",
            'workdir="$(pwd)"',
            'run_dir="$workdir/$STATESET_AGENT_RUN_REL"',
            'mkdir -p "$run_dir"',
            'prompt_file="$run_dir/prompt.md"',
            'set -- -p "$(cat "$prompt_file")" --output-format stream-json --verbose --permission-mode bypassPermissions',
            'if [ -n "${CLAUDE_MODEL:-}" ]; then set -- "$@" --model "$CLAUDE_MODEL"; fi',
            'if [ ! -f "$run_dir/started" ] && [ -f "$run_dir/system.md" ]; then set -- "$@" --append-system-prompt "$(cat "$run_dir/system.md")"; fi',
            'if [ -f "$run_dir/started" ]; then set -- "$@" --continue; fi',
            ': > "$run_dir/started"',
            'claude "$@"',
            "status=$?",
            'printf "%s\\n" "$status" > "$run_dir/exit_code"',
            'exit "$status"',
        ]
    ),
    "codex": "\n".join(
        [
            "set -u",
            'workdir="$(pwd)"',
            'run_dir="$workdir/$STATESET_AGENT_RUN_REL"',
            'mkdir -p "$run_dir"',
            'prompt_file="$run_dir/prompt.md"',
            'if [ ! -f "$run_dir/started" ] && [ -f "$run_dir/system.md" ]; then',
            '  { cat "$run_dir/system.md"; printf "\\n\\n"; cat "$run_dir/prompt.md"; } > "$run_dir/effective-prompt.md"',
            '  prompt_file="$run_dir/effective-prompt.md"',
            "fi",
            'if [ -f "$run_dir/started" ]; then',
            "  set -- exec resume --last --json --full-auto --skip-git-repo-check",
            "else",
            "  set -- exec --json --full-auto --skip-git-repo-check",
            "fi",
            ': > "$run_dir/started"',
            'if [ -n "${CODEX_MODEL:-}" ]; then set -- "$@" --model "$CODEX_MODEL"; fi',
            'codex "$@" "$(cat "$prompt_file")"',
            "status=$?",
            'printf "%s\\n" "$status" > "$run_dir/exit_code"',
            'exit "$status"',
        ]
    ),
    "gemini-cli": "\n".join(
        [
            "set -u",
            'workdir="$(pwd)"',
            'run_dir="$workdir/$STATESET_AGENT_RUN_REL"',
            'mkdir -p "$run_dir"',
            'prompt_file="$run_dir/prompt.md"',
            'if [ ! -f "$run_dir/started" ] && [ -f "$run_dir/system.md" ]; then',
            '  { cat "$run_dir/system.md"; printf "\\n\\n"; cat "$run_dir/prompt.md"; } > "$run_dir/effective-prompt.md"',
            '  prompt_file="$run_dir/effective-prompt.md"',
            "fi",
            "set -- --output-format stream-json --yolo",
            'if [ -f "$run_dir/started" ]; then set -- "$@" --resume latest; fi',
            ': > "$run_dir/started"',
            'if [ -n "${GEMINI_MODEL:-}" ]; then set -- "$@" --model "$GEMINI_MODEL"; fi',
            'gemini "$@" -p "$(cat "$prompt_file")"',
            "status=$?",
            'printf "%s\\n" "$status" > "$run_dir/exit_code"',
            'exit "$status"',
        ]
    ),
    "opencode": "\n".join(
        [
            "set -u",
            'workdir="$(pwd)"',
            'run_dir="$workdir/$STATESET_AGENT_RUN_REL"',
            'mkdir -p "$run_dir"',
            'prompt_file="$run_dir/prompt.md"',
            'if [ ! -f "$run_dir/started" ] && [ -f "$run_dir/system.md" ]; then',
            '  { cat "$run_dir/system.md"; printf "\\n\\n"; cat "$run_dir/prompt.md"; } > "$run_dir/effective-prompt.md"',
            '  prompt_file="$run_dir/effective-prompt.md"',
            "fi",
            "set -- run --format json",
            'if [ -f "$run_dir/started" ]; then set -- "$@" --continue; fi',
            ': > "$run_dir/started"',
            'if [ -n "${OPENCODE_MODEL:-}" ]; then set -- "$@" --model "$OPENCODE_MODEL"; fi',
            'opencode "$@" "$(cat "$prompt_file")"',
            "status=$?",
            'printf "%s\\n" "$status" > "$run_dir/exit_code"',
            'exit "$status"',
        ]
    ),
}

_GIT_BASELINE_SCRIPT = "\n".join(
    [
        "set -euo pipefail",
        "if [ ! -d .git ]; then",
        "  git init -q",
        '  git config user.email "buildr-swarm@local"',
        '  git config user.name "Buildr Swarm"',
        "  git add -A",
        '  git commit -q -m "buildr baseline" --allow-empty',
        "elif ! git rev-parse --verify HEAD >/dev/null 2>&1; then",
        '  git config user.email "buildr-swarm@local"',
        '  git config user.name "Buildr Swarm"',
        "  git add -A",
        '  git commit -q -m "buildr baseline" --allow-empty',
        "elif [ -n \"$(git status --porcelain -- . ':(exclude).stateset' ':(exclude).buildr')\" ]; then",
        '  git config user.email "buildr-swarm@local"',
        '  git config user.name "Buildr Swarm"',
        "  git add -A -- . ':(exclude).stateset' ':(exclude).buildr'",
        '  git commit -q -m "buildr local working tree baseline" --allow-empty',
        "fi",
    ]
)

_GIT_DIFF_COLLECT_SCRIPT = "\n".join(
    [
        "set -euo pipefail",
        "if [ ! -d .git ]; then exit 0; fi",
        "git add -N -- . ':(exclude).stateset' ':(exclude).buildr' 2>/dev/null || true",
        "git diff --binary HEAD -- . ':(exclude).stateset' ':(exclude).buildr'",
    ]
)


def _save_direct_patch(store, swarm_id, worker_id, diff_text):
    """Save a worker's collected unified git diff under swarms/<id>/patches/."""
    text = str(diff_text or "")
    if not text.strip():
        return None
    raw = text.encode("utf-8", errors="replace")
    if len(raw) > _MAX_PATCH_BYTES:
        raw = raw[:_MAX_PATCH_BYTES]
        text = raw.decode("utf-8", errors="replace")
    safe_wid = re.sub(r"[^A-Za-z0-9._-]+", "_", str(worker_id))[:64] or "worker"
    patch_dir = store.patches_dir(swarm_id)
    patch_dir.mkdir(parents=True, exist_ok=True)
    path = patch_dir / (safe_wid + ".patch")
    path.write_bytes(raw)
    changed_files: List[str] = []
    added = 0
    removed = 0
    for line in text.splitlines():
        if line.startswith("+++ b/"):
            rel = line[6:].strip()
            if rel and rel != "/dev/null" and rel not in changed_files:
                changed_files.append(rel)
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return dict(
        worker_id=str(worker_id),
        files=changed_files,
        local_path=str(path),
        bytes=len(raw),
        lines_added=added,
        lines_removed=removed,
        sha256=hashlib.sha256(raw).hexdigest(),
    )


def _direct_worker_env(definition, worker, swarm_id, run_rel):
    env: Dict[str, str] = dict(definition.get("env") or {})
    env.update(
        dict(
            IS_SANDBOX="1",
            STATESET_SWARM_ID=swarm_id,
            STATESET_WORKER_ID=worker["id"],
            STATESET_WORKER_ROLE=worker["role"],
            STATESET_AGENT_RUN_REL=run_rel,
        )
    )
    provider = worker["provider"]
    model = worker.get("model") or definition.get("model")
    if provider == "agy":
        if model:
            env["AGY_MODEL"] = model
        if worker.get("effort") or definition.get("effort"):
            env["AGY_EFFORT"] = str(worker.get("effort") or definition.get("effort"))
        if worker.get("mode") or definition.get("agent_mode"):
            env["AGY_MODE"] = str(worker.get("mode") or definition.get("agent_mode"))
    elif provider == "claude-code" and model:
        env["CLAUDE_MODEL"] = model
    elif provider == "codex" and model:
        env["CODEX_MODEL"] = model
    elif provider == "gemini-cli" and model:
        env["GEMINI_MODEL"] = model
    elif provider == "opencode" and model:
        env["OPENCODE_MODEL"] = model
    return env


def _run_closed_loop_rust_verification(
    store,
    client,
    swarm_id,
    definition,
    patches,
    acc,
    final_state,
    reason,
    poll_interval=2.5,
):
    """Run optional closed-loop Cloud Rust Patch Verification on sandbox-rust."""
    from . import swarm_builds

    rust_cfg = definition.get("rust_verify")
    if not (
        final_state == "succeeded"
        and definition.get("auto_verify_rust")
        and isinstance(rust_cfg, dict)
        and not store.is_cancel_requested(swarm_id)
        and (patches or rust_cfg.get("verify_without_patches"))
    ):
        return final_state, reason

    strategy = rust_cfg.get("strategy", "combined")
    if strategy == "per_worker" and len(patches) > 1:
        verify_ids: Dict[str, str] = {}
        for p in patches:
            wid = str(p.get("worker_id") or "worker")
            vspec = dict(
                swarm_id=swarm_id,
                worker_ids=[wid],
                name="rust-verify-{}-{}".format(swarm_id[:8], wid)[:128],
                cwd=rust_cfg["cwd"],
                action=rust_cfg["action"],
                packages=rust_cfg.get("packages"),
                max_workers=rust_cfg["max_workers"],
                test_runner=rust_cfg["test_runner"],
                sccache=rust_cfg["sccache"],
                cache_mode=rust_cfg["cache_mode"],
                cpus=rust_cfg["cpus"],
                memory=rust_cfg["memory"],
                timeout_seconds=rust_cfg["timeout_seconds"],
                base_url=definition.get("base_url"),
            )
            verify_ids[wid] = create_verify_swarm(store, vspec)
        acc["rust_verify_swarm_ids"] = list(verify_ids.values())
        acc["rust_verify_swarm_id"] = next(iter(verify_ids.values()))
        store.update_swarm(
            swarm_id,
            accounting=acc,
            reason="Verifying {} patch(es) in parallel across {} sandbox-rust swarms".format(
                len(patches), len(verify_ids)
            ),
        )

        def _run_verify_child(wid_vid):
            wid, vid = wid_vid
            swarm_builds.control(
                vid,
                client=client,
                poll_interval=poll_interval,
                state_root=store.root,
            )
            return wid, store.get_swarm(vid)

        per_worker_res: Dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=min(4, max(1, len(verify_ids)))) as vpool:
            vfuts = [
                vpool.submit(_run_verify_child, item) for item in verify_ids.items()
            ]
            for vfut in as_completed(vfuts):
                wid, vrow = vfut.result()
                per_worker_res[wid] = dict(
                    swarm_id=vrow["id"],
                    state=vrow["state"],
                    verified=(vrow["state"] == "succeeded"),
                    worker_counts=vrow["worker_counts"],
                    reason=vrow.get("reason") or "",
                )
        vstates = [entry["state"] for entry in per_worker_res.values()]
        agg_state = (
            "uncertain"
            if any(s == "uncertain" for s in vstates)
            else (
                "succeeded"
                if vstates and all(s == "succeeded" for s in vstates)
                else (
                    "cancelled"
                    if any(s == "cancelled" for s in vstates)
                    and not any(s == "failed" for s in vstates)
                    else "failed"
                )
            )
        )
        acc["rust_verification"] = dict(
            strategy="per_worker",
            swarm_id=acc["rust_verify_swarm_id"],
            swarm_ids=list(verify_ids.values()),
            state=agg_state,
            patches_verified=sum(1 for e in per_worker_res.values() if e["verified"]),
            patches_total=len(per_worker_res),
            per_worker=per_worker_res,
        )
        if agg_state != "succeeded" and rust_cfg.get("require_rust_verification", True):
            failed_wids = [w for w, e in per_worker_res.items() if not e["verified"]]
            return (
                agg_state,
                "Cloud Rust per-worker patch verification failed for: "
                + ", ".join(failed_wids[:8]),
            )
        return final_state, ""

    verify_spec = dict(
        swarm_id=swarm_id,
        cwd=rust_cfg["cwd"],
        action=rust_cfg["action"],
        packages=rust_cfg.get("packages"),
        max_workers=rust_cfg["max_workers"],
        test_runner=rust_cfg["test_runner"],
        sccache=rust_cfg["sccache"],
        cache_mode=rust_cfg["cache_mode"],
        cpus=rust_cfg["cpus"],
        memory=rust_cfg["memory"],
        timeout_seconds=rust_cfg["timeout_seconds"],
        allow_empty_patches=bool(rust_cfg.get("verify_without_patches")),
        base_url=definition.get("base_url"),
    )
    verify_id = create_verify_swarm(store, verify_spec)
    acc["rust_verify_swarm_id"] = verify_id
    store.update_swarm(
        swarm_id,
        accounting=acc,
        reason="Verifying {} collected patch(es) in Cloud Rust Build Swarm {}".format(
            len(patches), verify_id
        ),
    )
    swarm_builds.control(
        verify_id,
        client=client,
        poll_interval=poll_interval,
        state_root=store.root,
    )
    verify_row = store.get_swarm(verify_id)
    acc["rust_verification"] = dict(
        strategy="combined",
        swarm_id=verify_id,
        state=verify_row["state"],
        worker_counts=verify_row["worker_counts"],
        reason=verify_row.get("reason") or "",
        patches_verified=len(patches),
    )
    if verify_row["state"] != "succeeded" and rust_cfg.get(
        "require_rust_verification", True
    ):
        new_state = (
            "uncertain"
            if verify_row["state"] == "uncertain"
            else ("cancelled" if verify_row["state"] == "cancelled" else "failed")
        )
        return (
            new_state,
            "Cloud Rust patch verification ({}) {}: {}".format(
                verify_id,
                verify_row["state"],
                verify_row.get("reason") or "check build logs",
            ),
        )
    return final_state, ""


def _run_direct_coding_worker(
    store,
    client,
    swarm_id,
    definition,
    worker,
    sandbox_id,
    upstream_outputs,
    poll_interval=1.0,
):
    """Run one coding worker directly in an isolated StateSet Sandbox via base64 /files + /processes."""
    from . import swarm_builds

    wid = worker["id"]
    provider = worker["provider"]
    launcher = _DIRECT_PROVIDER_LAUNCHERS.get(provider)
    if not launcher:
        store.update_worker(
            swarm_id,
            wid,
            state="failed",
            finished=time.time(),
            reason="Unsupported direct coding provider: " + str(provider),
        )
        return dict(worker_id=wid, state="failed", patch=None, summary="")

    log_path = store.worker_log_path(swarm_id, wid)
    run_rel = ".stateset/swarm/{}/{}".format(swarm_id, wid)
    run_abs = "/workspace/" + run_rel
    base_prompt = str(worker["prompt"])
    dep_blocks: List[str] = []
    for dep_id in worker.get("depends_on") or []:
        dep_summary = str(upstream_outputs.get(dep_id) or "").strip()
        if dep_summary:
            dep_blocks.append(
                "### Upstream worker `{}`\n{}".format(dep_id, dep_summary)
            )
    if dep_blocks:
        base_prompt = (
            "## Upstream Worker Context\n\n"
            + "\n\n".join(dep_blocks)
            + "\n\n## Your Task\n\n"
            + base_prompt
        )
    sys_prompt = str(worker.get("system_prompt") or "").strip()
    if provider == "agy" and sys_prompt:
        base_prompt = "System Instructions:\n{}\n\n{}".format(sys_prompt, base_prompt)

    verify_cmd = worker.get("verify_command")
    max_fix_attempts = int(worker.get("max_fix_attempts", 0)) if verify_cmd else 0
    require_verify = bool(worker.get("require_verification", bool(verify_cmd)))
    worker_env = _direct_worker_env(definition, worker, swarm_id, run_rel)
    timeout_s = int(worker.get("timeout_seconds") or definition["timeout_seconds"])

    store.update_worker(
        swarm_id, wid, state="running", sandbox_id=sandbox_id, started=time.time()
    )

    attempt = 0
    last_exit = 0
    last_tail = ""
    verify_passed = True if not verify_cmd else False
    verify_output = ""
    current_prompt = base_prompt

    while True:
        if store.is_cancel_requested(swarm_id):
            store.update_worker(
                swarm_id,
                wid,
                state="cancelled",
                finished=time.time(),
                reason="Cancelled before attempt {}".format(attempt + 1),
            )
            return dict(worker_id=wid, state="cancelled", patch=None, summary="")

        stage_files = [
            dict(path=run_abs + "/prompt.md", content=current_prompt.encode("utf-8")),
            dict(
                path=run_abs + "/launcher.sh", content=(launcher + "\n").encode("utf-8")
            ),
        ]
        if attempt == 0 and sys_prompt and provider != "agy":
            stage_files.append(
                dict(path=run_abs + "/system.md", content=sys_prompt.encode("utf-8"))
            )
        try:
            client.write_files(sandbox_id, stage_files)
            proc = client.start_process(
                sandbox_id,
                ["bash", run_rel + "/launcher.sh"],
                working_dir="/workspace",
                env=worker_env,
                name="buildr-code-{}-a{}".format(wid, attempt + 1)[:63],
                timeout_seconds=timeout_s,
                idempotency_key="buildr-codeproc-{}-{}-{}".format(
                    swarm_id, wid, attempt
                ),
            )
        except SandboxApiError as err:
            state = "uncertain" if err.outcome_unknown else "failed"
            swarm_builds._append_log(log_path, err.message + "\n")
            store.update_worker(
                swarm_id,
                wid,
                state=state,
                finished=time.time(),
                reason="Direct coding worker launch error: " + err.message[:400],
            )
            return dict(worker_id=wid, state=state, patch=None, summary="")

        proc_id = str(proc.get("process_id") or proc.get("id") or "")
        if not proc_id:
            store.update_worker(
                swarm_id,
                wid,
                state="uncertain",
                finished=time.time(),
                reason="Direct coding process launch omitted process_id; inspect before retrying",
            )
            return dict(worker_id=wid, state="uncertain", patch=None, summary="")

        store.update_worker(swarm_id, wid, state="running", process_id=proc_id)
        stdout_offset = 0
        stderr_offset = 0
        cancelled_remote = False
        deadline = time.monotonic() + float(timeout_s) + 60.0
        consecutive_errors = 0

        def _drain(stream_name, current_offset):
            offset = current_offset
            for _ in range(8):
                try:
                    chunk = client.read_process_logs(
                        sandbox_id,
                        proc_id,
                        stream=stream_name,
                        offset=offset,
                        limit=65536,
                    )
                except SandboxApiError:
                    break
                text, next_off, eof = swarm_builds._decode_log_chunk(chunk)
                if text:
                    swarm_builds._append_log(log_path, text)
                if isinstance(next_off, int) and next_off > offset:
                    offset = next_off
                else:
                    break
                if eof:
                    break
            return offset

        final_proc_state = "running"
        exit_code = None
        while True:
            if store.is_cancel_requested(swarm_id) and not cancelled_remote:
                cancelled_remote = True
                try:
                    client.kill_process(sandbox_id, proc_id, grace_seconds=3)
                except SandboxApiError:
                    pass
            try:
                pinfo = client.get_process(sandbox_id, proc_id)
                consecutive_errors = 0
            except SandboxApiError as err:
                if (
                    err.status in (429, 502, 503, 504)
                    and consecutive_errors < 6
                    and time.monotonic() < deadline
                ):
                    consecutive_errors += 1
                    time.sleep(min(10.0, max(poll_interval, 0.05) * consecutive_errors))
                    continue
                state = "uncertain" if err.outcome_unknown else "failed"
                store.update_worker(
                    swarm_id,
                    wid,
                    state=state,
                    finished=time.time(),
                    reason="Process poll error: " + err.message[:400],
                )
                return dict(worker_id=wid, state=state, patch=None, summary="")

            stdout_offset = _drain("stdout", stdout_offset)
            stderr_offset = _drain("stderr", stderr_offset)

            pstatus = str(pinfo.get("status") or "").lower()
            if pstatus in ("exited", "stopped", "killed", "failed", "timed_out"):
                final_proc_state = pstatus
                exit_code = pinfo.get("exit_code")
                break
            if time.monotonic() >= deadline:
                final_proc_state = "timed_out"
                break
            time.sleep(min(poll_interval, max(0.02, deadline - time.monotonic())))

        stdout_offset = _drain("stdout", stdout_offset)
        stderr_offset = _drain("stderr", stderr_offset)

        if cancelled_remote or store.is_cancel_requested(swarm_id):
            store.update_worker(
                swarm_id,
                wid,
                state="cancelled",
                exit_code=exit_code,
                finished=time.time(),
                reason="Cancelled",
            )
            return dict(worker_id=wid, state="cancelled", patch=None, summary="")

        if final_proc_state == "timed_out":
            store.update_worker(
                swarm_id,
                wid,
                state="uncertain",
                finished=time.time(),
                reason="Direct coding worker wait deadline exceeded",
            )
            return dict(worker_id=wid, state="uncertain", patch=None, summary="")

        last_exit = int(exit_code) if exit_code is not None else 1
        if log_path.is_file():
            try:
                last_tail = log_path.read_text(encoding="utf-8", errors="replace")[
                    -2000:
                ].strip()
            except OSError:
                last_tail = ""

        if last_exit != 0:
            store.update_worker(
                swarm_id,
                wid,
                state="failed",
                exit_code=last_exit,
                finished=time.time(),
                reason="Coding agent ({}) exited with code {}".format(
                    provider, last_exit
                ),
            )
            return dict(worker_id=wid, state="failed", patch=None, summary=last_tail)

        if not verify_cmd:
            verify_passed = True
            break

        try:
            vres = client.execute(
                sandbox_id,
                ["bash", "-lc", verify_cmd],
                working_dir="/workspace",
                timeout_ms=min(1800000, max(30000, timeout_s * 1000)),
            )
        except SandboxApiError as err:
            state = "uncertain" if err.outcome_unknown else "failed"
            store.update_worker(
                swarm_id,
                wid,
                state=state,
                finished=time.time(),
                reason="verify_command execution failed: " + err.message[:400],
            )
            return dict(worker_id=wid, state=state, patch=None, summary=last_tail)

        vcode = int(vres.get("exit_code", 1))
        verify_output = (
            (vres.get("stdout") or "") + "\n" + (vres.get("stderr") or "")
        ).strip()
        swarm_builds._append_log(
            log_path,
            "\n--- verify_command (attempt {}, exit={}) ---\n{}\n".format(
                attempt + 1, vcode, verify_output[-4000:]
            ),
        )
        if vcode == 0:
            verify_passed = True
            break
        if attempt >= max_fix_attempts:
            verify_passed = False
            break
        attempt += 1
        current_prompt = (
            "The verification command `{}` failed with exit code {} on attempt {}.\n\n"
            "Fix the workspace so the verification command passes cleanly.\n\n"
            "Output:\n```\n{}\n```\n"
        ).format(verify_cmd, vcode, attempt, verify_output[-6000:])

    if verify_cmd and not verify_passed and require_verify:
        store.update_worker(
            swarm_id,
            wid,
            state="failed",
            exit_code=1,
            finished=time.time(),
            reason="verify_command failed after {} attempt(s)".format(attempt + 1),
        )
        return dict(worker_id=wid, state="failed", patch=None, summary=last_tail)

    patch_entry = None
    if definition.get("collect_git_patches", True):
        try:
            dres = client.execute(
                sandbox_id,
                encode_shell_script(_GIT_DIFF_COLLECT_SCRIPT),
                working_dir="/workspace",
                timeout_ms=60000,
            )
            if (
                int(dres.get("exit_code", 1)) == 0
                and (dres.get("stdout") or "").strip()
            ):
                patch_entry = _save_direct_patch(
                    store, swarm_id, wid, dres.get("stdout") or ""
                )
        except SandboxApiError:
            pass

    diag = dict(
        provider=provider,
        execution_mode="direct",
        attempts=attempt + 1,
        verified=verify_passed,
        summary=(
            "direct {} ok ({} patch file(s))".format(
                provider, len(patch_entry["files"]) if patch_entry else 0
            )
        ),
    )
    store.update_worker(
        swarm_id,
        wid,
        state="succeeded",
        exit_code=0,
        finished=time.time(),
        reason="",
        diagnostics=diag,
    )
    return dict(
        worker_id=wid,
        state="succeeded",
        patch=patch_entry,
        summary=last_tail[-1200:] if last_tail else diag["summary"],
    )


def _run_direct_code_swarm_body(store, client, swarm_id, poll_interval=1.0):
    """Execute a ``mode='code'`` AI coding swarm directly across StateSet Sandboxes.

    Uses base64 ``/files`` staging and supervised ``/processes`` execution with
    wave-by-wave DAG scheduling, zero local CPU/RAM reservations, git diff patch
    fan-in, and optional closed-loop ``sandbox-rust`` verification.
    """
    from . import swarm_builds

    swarm = store.get_swarm(swarm_id)
    definition = swarm["definition"]
    workers = definition["dag"]["workers"]
    waves = definition["dag"]["waves"]
    session_id = swarm_builds.swarm_session_id(swarm_id)
    pool_size = max(1, min(definition["max_workers"], definition["dag"]["max_width"]))
    keep_sandboxes = bool(definition.get("keep_sandboxes", False))

    store.update_swarm(swarm_id, state="preparing", started=time.time())
    all_sandbox_ids: List[str] = []
    temp_snapshot: Optional[tuple] = None
    notes: List[str] = []
    archive_cache: Dict[str, Any] = {}

    try:
        # Prepare a CSI CoW base snapshot when fanning out >1 parallel coding sandboxes
        base_sb_id = None
        snap_id = None
        direct_sync_lock = threading.Lock()
        direct_sync_state: Dict[str, Any] = dict(mode="pending", bytes=0)
        if pool_size > 1:
            try:
                base_resp = client.create_sandbox(
                    swarm_builds._sandbox_create_payload(
                        definition, durable=True, session_id=session_id
                    ),
                    idempotency_key="buildr-direct-base-" + swarm_id,
                )
                base_sb_id = base_resp.get("sandbox_id") or base_resp.get("id")
                if base_sb_id:
                    all_sandbox_ids.append(base_sb_id)
                    if str(base_resp.get("status") or "").lower() != "running":
                        client.wait_for_sandbox(
                            base_sb_id,
                            cancel_check=lambda: store.is_cancel_requested(swarm_id),
                        )
                    base_sync_info = swarm_builds._sync_workspace_into_sandbox(
                        client,
                        base_sb_id,
                        definition["cwd"],
                        sync_mode="archive",
                        archive_cache=archive_cache,
                    )
                    direct_sync_state["bytes"] += int(
                        base_sync_info.get("uploaded_bytes") or 0
                    )
                    direct_sync_state["mode"] = str(
                        base_sync_info.get("sync_mode") or "archive"
                    )
                    client.execute(
                        base_sb_id,
                        encode_shell_script(_GIT_BASELINE_SCRIPT),
                        working_dir="/workspace",
                        timeout_ms=60000,
                    )
                    snap = client.create_snapshot(
                        base_sb_id, name="buildr-code-" + swarm_id[:10]
                    )
                    snap_id = snap.get("snapshot_id") or snap.get("id")
                    if snap_id:
                        temp_snapshot = (base_sb_id, snap_id)
                        direct_sync_state["mode"] = "snapshot_fork"
            except SandboxApiError as err:
                notes.append(
                    "Direct CSI CoW base snapshot unavailable ({}); using parallel ephemeral sandboxes".format(
                        err.code
                    )
                )
                snap_id = None

        store.update_swarm(swarm_id, state="running")
        workers_by_id = {w["id"]: w for w in workers}
        outcomes: Dict[str, str] = {}
        upstream_outputs: Dict[str, str] = {}
        patches: List[Dict[str, Any]] = []

        def _provision_worker_sandbox(wid):
            if snap_id and base_sb_id:
                forked = client.fork_from_snapshot(
                    base_sb_id,
                    snap_id,
                    options=swarm_builds._sandbox_create_payload(
                        definition, durable=False, session_id=session_id
                    ),
                    idempotency_key="buildr-direct-fork-{}-{}".format(swarm_id, wid),
                )
                sb_id = forked.get("sandbox_id") or forked.get("id")
                if not sb_id:
                    raise SandboxApiError(
                        "Snapshot fork returned no sandbox_id",
                        code="INVALID_RESPONSE",
                    )
                all_sandbox_ids.append(sb_id)
                if str(forked.get("status") or "").lower() != "running":
                    client.wait_for_sandbox(
                        sb_id,
                        cancel_check=lambda: store.is_cancel_requested(swarm_id),
                    )
                return sb_id
            created = client.create_sandbox(
                swarm_builds._sandbox_create_payload(
                    definition, durable=False, session_id=session_id
                ),
                idempotency_key="buildr-direct-sb-{}-{}".format(swarm_id, wid),
            )
            sb_id = created.get("sandbox_id") or created.get("id")
            if not sb_id:
                raise SandboxApiError(
                    "Sandbox create returned no sandbox_id",
                    code="INVALID_RESPONSE",
                )
            all_sandbox_ids.append(sb_id)
            if str(created.get("status") or "").lower() != "running":
                client.wait_for_sandbox(
                    sb_id,
                    cancel_check=lambda: store.is_cancel_requested(swarm_id),
                )
            sync_info = swarm_builds._sync_workspace_into_sandbox(
                client,
                sb_id,
                definition["cwd"],
                sync_mode="archive",
                archive_cache=archive_cache,
            )
            with direct_sync_lock:
                direct_sync_state["bytes"] += int(sync_info.get("uploaded_bytes") or 0)
                if direct_sync_state["mode"] == "pending":
                    direct_sync_state["mode"] = str(
                        sync_info.get("sync_mode") or "archive"
                    )
            client.execute(
                sb_id,
                encode_shell_script(_GIT_BASELINE_SCRIPT),
                working_dir="/workspace",
                timeout_ms=60000,
            )
            return sb_id

        def _execute_one(w):
            wid = w["id"]
            if store.is_cancel_requested(swarm_id):
                store.update_worker(
                    swarm_id,
                    wid,
                    state="cancelled",
                    finished=time.time(),
                    reason="Cancelled before provisioning",
                )
                return dict(worker_id=wid, state="cancelled", patch=None, summary="")
            failed_deps = [
                d for d in (w.get("depends_on") or []) if outcomes.get(d) != "succeeded"
            ]
            if failed_deps and not w.get("continue_on_failure"):
                store.update_worker(
                    swarm_id,
                    wid,
                    state="skipped",
                    finished=time.time(),
                    reason="Skipped due to upstream failure: " + ", ".join(failed_deps),
                )
                return dict(worker_id=wid, state="skipped", patch=None, summary="")
            store.update_worker(swarm_id, wid, state="provisioning")
            sb_id = None
            try:
                sb_id = _provision_worker_sandbox(wid)
                return _run_direct_coding_worker(
                    store,
                    client,
                    swarm_id,
                    definition,
                    w,
                    sb_id,
                    upstream_outputs,
                    poll_interval=poll_interval,
                )
            except SandboxApiError as err:
                state = "uncertain" if err.outcome_unknown else "failed"
                store.update_worker(
                    swarm_id,
                    wid,
                    state=state,
                    finished=time.time(),
                    reason="Sandbox provisioning failed: " + err.message[:400],
                )
                return dict(worker_id=wid, state=state, patch=None, summary="")
            finally:
                if sb_id and not keep_sandboxes:
                    try:
                        client.stop_sandbox(sb_id)
                    except SandboxApiError:
                        pass

        for wave in waves:
            wave_workers = [workers_by_id[wid] for wid in wave]
            with ThreadPoolExecutor(
                max_workers=min(pool_size, max(1, len(wave_workers)))
            ) as pool:
                futs = {pool.submit(_execute_one, w): w["id"] for w in wave_workers}
                for fut in as_completed(futs):
                    wid = futs[fut]
                    try:
                        res = fut.result()
                    except Exception as exc:
                        store.update_worker(
                            swarm_id,
                            wid,
                            state="failed",
                            finished=time.time(),
                            reason="Direct coding worker error: " + str(exc)[:400],
                        )
                        res = dict(
                            worker_id=wid, state="failed", patch=None, summary=""
                        )
                    outcomes[wid] = res["state"]
                    if res.get("summary"):
                        upstream_outputs[wid] = res["summary"]
                    if res.get("patch"):
                        patches.append(res["patch"])

        w_states = list(outcomes.values())
        if any(s == "uncertain" for s in w_states):
            final_state = "uncertain"
            reason = "One or more direct coding workers ended uncertain; inspect with `buildr swarm reconcile {}`".format(
                swarm_id
            )
        elif store.is_cancel_requested(swarm_id) or any(
            s == "cancelled" for s in w_states
        ):
            final_state = "cancelled"
            reason = "Direct coding swarm cancelled"
        elif w_states and all(s == "succeeded" for s in w_states):
            final_state = "succeeded"
            reason = ""
        else:
            final_state = "failed"
            bad = [wid for wid, st in outcomes.items() if st != "succeeded"]
            reason = "Failed direct coding workers: " + ", ".join(bad[:8])

        row = store.get_swarm(swarm_id)
        acc = dict(row.get("accounting") or {})
        acc["session_id"] = session_id
        acc["execution_mode"] = "direct"
        acc["patches_collected"] = len(patches)
        if direct_sync_state["mode"] != "pending":
            acc["sync_mode"] = direct_sync_state["mode"]
            acc["sync_bytes"] = direct_sync_state["bytes"]
        if snap_id:
            acc["base_snapshot_id"] = str(snap_id)
            acc["forked"] = True
        if notes:
            acc["notes"] = notes
        store.update_swarm(swarm_id, accounting=acc, patches=patches)

        final_state, reason = _run_closed_loop_rust_verification(
            store,
            client,
            swarm_id,
            definition,
            patches,
            acc,
            final_state,
            reason,
            poll_interval=poll_interval,
        )

        src = swarm.get("source") or {}
        if definition.get("track_source"):
            finished_src = capture_source(definition["cwd"])
            src["finished"] = finished_src
            if "submitted" in src:
                src["changed_during_run"] = source_changed(
                    src["submitted"], finished_src
                )

        store.update_swarm(
            swarm_id,
            state=final_state,
            finished=time.time(),
            reason=reason,
            accounting=acc,
            patches=patches,
            source=src,
        )
    except SandboxApiError as err:
        state = "uncertain" if err.outcome_unknown else "failed"
        store.update_swarm(
            swarm_id,
            state=state,
            finished=time.time(),
            reason="Direct coding swarm error ({}): {}".format(
                err.code, err.message[:500]
            ),
        )
    except Exception as exc:
        store.update_swarm(
            swarm_id,
            state="failed",
            finished=time.time(),
            reason="Direct coding swarm controller error: " + str(exc)[:500],
        )
    finally:
        if temp_snapshot is not None:
            try:
                client.delete_snapshot(temp_snapshot[0], temp_snapshot[1])
            except SandboxApiError:
                pass
        if not keep_sandboxes:
            for sb_id in list(dict.fromkeys(all_sandbox_ids)):
                try:
                    client.stop_sandbox(sb_id)
                except SandboxApiError:
                    pass
            if client.api_key:
                swarm_builds._sweep_session_orphans(client, session_id)


def run_code_swarm_body(store, client, swarm_id, poll_interval=2.5):
    """Execute a ``mode='code'`` AI coding swarm + optional Cloud Rust patch verification."""
    from . import swarm_builds

    swarm = store.get_swarm(swarm_id)
    definition = swarm["definition"]
    if definition.get("execution_mode") == "direct":
        _run_direct_code_swarm_body(
            store, client, swarm_id, poll_interval=min(poll_interval, 1.5)
        )
        return
    ws = definition["workspace"]
    repo_url = (ws.get("git") or {}).get("remote_url") or ""
    session_id = swarm_builds.swarm_session_id(swarm_id)
    base_env = swarm_builds._base_cargo_env(definition)
    base_sandbox_id = None

    store.update_swarm(swarm_id, state="preparing", started=time.time())
    try:
        (
            base_sandbox_id,
            _use_remote,
            resolved_image,
            notes,
        ) = prepare_managed_base_sandbox(store, client, swarm_id, definition)

        budget_payload: Dict[str, Any] = dict(max_usd=definition["budget_usd"])
        if definition.get("budget_tokens") is not None:
            budget_payload["max_tokens"] = int(definition["budget_tokens"])

        workers_payload = []
        for w in definition["dag"]["workers"]:
            entry: Dict[str, Any] = dict(
                id=w["id"],
                role=w["role"],
                prompt=w["prompt"],
                depends_on=list(w.get("depends_on") or []),
                provider=w["provider"],
                egress_profile=w["egress_profile"],
                timeout_seconds=w["timeout_seconds"],
            )
            for opt in (
                "system_prompt",
                "model",
                "effort",
                "mode",
                "continue_on_failure",
                "verify_command",
                "max_fix_attempts",
                "require_verification",
            ):
                if w.get(opt) is not None:
                    entry[opt] = w[opt]
            workers_payload.append(entry)

        payload: Dict[str, Any] = dict(
            task=definition["task"],
            workers=workers_payload,
            max_concurrency=min(len(workers_payload), definition["max_workers"]),
            collect_git_patches=bool(definition.get("collect_git_patches", True)),
            keep_sandboxes=bool(definition.get("keep_sandboxes", False)),
            egress_profile=definition["egress_profile"],
            budget=budget_payload,
            env=base_env,
            cpus=definition["cpus"],
            memory=definition["memory"],
            timeout_seconds=definition["timeout_seconds"],
        )
        if definition.get("preset") and not definition.get("custom_workers_supplied"):
            payload["preset"] = definition["preset"]
        if definition.get("focus"):
            payload["focus"] = definition["focus"]
        if definition.get("model"):
            payload["model"] = definition["model"]
        if definition.get("effort"):
            payload["effort"] = definition["effort"]
        if definition.get("agent_mode"):
            payload["mode"] = definition["agent_mode"]
        if definition.get("require_wave_approval"):
            payload["require_wave_approval"] = True
        if definition.get("wave_gates"):
            payload["wave_gates"] = list(definition["wave_gates"])
        if definition.get("services"):
            payload["services"] = list(definition["services"])
        if definition.get("verify_command"):
            payload["verify_command"] = definition["verify_command"]
            payload["max_fix_attempts"] = definition["max_fix_attempts"]
            payload["require_verification"] = definition["require_verification"]
        if resolved_image:
            payload["image"] = resolved_image
        if isinstance(definition.get("inference"), dict) and definition["inference"]:
            payload["inference"] = definition["inference"]
        if base_sandbox_id:
            payload["base_sandbox_id"] = base_sandbox_id
            payload["fork_from_base"] = True
        elif repo_url:
            payload["repo_url"] = repo_url
            payload["hot_fork"] = True

        created = client.create_managed_swarm(
            payload, idempotency_key="buildr-code-" + swarm_id
        )
        managed_id = str(created.get("id") or created.get("swarm_id") or "")
        if not managed_id:
            raise SandboxApiError(
                "Managed coding swarm create returned no id",
                code="INVALID_RESPONSE",
                outcome_unknown=True,
            )
        store.update_swarm(swarm_id, state="running", managed_swarm_id=managed_id)

        wait_budget = max(
            180.0,
            float(definition["timeout_seconds"]) * max(1, len(workers_payload)) + 180.0,
        )
        deadline = time.monotonic() + wait_budget
        cancel_sent = False
        cancel_deadline = None
        consecutive_errors = 0
        timed_out_waiting = False
        remote: Dict[str, Any] = {}
        last_gate_state = None

        while True:
            if store.is_cancel_requested(swarm_id) and not cancel_sent:
                cancel_sent = True
                cancel_deadline = time.monotonic() + 30.0
                try:
                    client.cancel_managed_swarm(managed_id, stop_sandboxes=True)
                except SandboxApiError:
                    pass
            try:
                remote = client.get_managed_swarm(managed_id)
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
                            max(0.02, backoff),
                            max(0.02, deadline - time.monotonic()),
                        )
                    )
                    continue
                raise

            swarm_builds._sync_managed_workers(
                store, client, swarm_id, managed_id, remote
            )
            rstatus = str(remote.get("status") or "").lower()

            # Surface wave approval gates promptly so CLI/MCP/TUI can approve live
            if rstatus == "awaiting_approval" and last_gate_state != rstatus:
                last_gate_state = rstatus
                cur = store.get_swarm(swarm_id)
                cur_acc = dict(cur.get("accounting") or {})
                cur_acc["awaiting_approval"] = True
                store.update_swarm(
                    swarm_id,
                    accounting=cur_acc,
                    reason="Paused at wave approval gate; run `buildr swarm approve {}` to continue".format(
                        swarm_id
                    ),
                )
            elif (
                rstatus != "awaiting_approval"
                and last_gate_state == "awaiting_approval"
            ):
                last_gate_state = rstatus
                cur = store.get_swarm(swarm_id)
                cur_acc = dict(cur.get("accounting") or {})
                cur_acc["awaiting_approval"] = False
                store.update_swarm(swarm_id, accounting=cur_acc, reason="")

            if rstatus in swarm_builds._MANAGED_TERMINAL:
                break
            if cancel_deadline is not None and time.monotonic() >= cancel_deadline:
                timed_out_waiting = True
                break
            if time.monotonic() >= deadline:
                timed_out_waiting = True
                break
            time.sleep(min(poll_interval, max(0.02, deadline - time.monotonic())))

        patches: List[Dict[str, Any]] = []
        if not timed_out_waiting and definition.get("collect_git_patches", True):
            try:
                patches_resp = client.get_managed_swarm_patches(managed_id)
                patches = swarm_builds._save_managed_patches(
                    store, swarm_id, patches_resp
                )
            except SandboxApiError:
                pass

        rstatus = str(remote.get("status") or "unknown").lower()
        if timed_out_waiting:
            final_state = "uncertain"
            reason = (
                "Controller wait deadline exceeded while remote Managed Swarm {} remained {} "
                "(inspect with `buildr swarm reconcile {}` or cancel explicitly)"
            ).format(managed_id, rstatus, swarm_id)
        else:
            final_state = (
                "succeeded"
                if rstatus == "completed"
                else ("cancelled" if rstatus == "cancelled" else "failed")
            )
            remote_err = str(remote.get("error") or "").strip()
            if final_state == "succeeded":
                reason = ""
            elif remote_err:
                reason = "Managed coding swarm {}: {}".format(rstatus, remote_err[:500])
            else:
                reason = "Managed coding swarm ended with status: " + rstatus

        row = store.get_swarm(swarm_id)
        acc = dict(row.get("accounting") or {})
        acc["session_id"] = session_id
        acc["awaiting_approval"] = False
        if resolved_image:
            acc["cloud_image"] = resolved_image
        pool = remote.get("sandbox_pool")
        if isinstance(pool, dict):
            if pool.get("base_snapshot_id"):
                acc["base_snapshot_id"] = str(pool["base_snapshot_id"])
            if "forked" in pool:
                acc["forked"] = bool(pool.get("forked"))
        if isinstance(remote.get("budget"), dict):
            acc["budget"] = remote["budget"]
        if isinstance(remote.get("patches_summary"), dict):
            acc["patches_summary"] = remote["patches_summary"]
        if remote.get("synthesis_summary"):
            acc["synthesis_summary"] = str(remote["synthesis_summary"])[:1500]
        if notes:
            acc["notes"] = notes

        # Save collected patches BEFORE launching closed-loop Rust verification!
        store.update_swarm(swarm_id, accounting=acc, patches=patches)

        # Optional Closed-Loop Cloud Rust Build Verification on sandbox-rust (0 local CPU)
        final_state, reason = _run_closed_loop_rust_verification(
            store,
            client,
            swarm_id,
            definition,
            patches,
            acc,
            final_state,
            reason,
            poll_interval=poll_interval,
        )

        src = swarm.get("source") or {}
        if definition.get("track_source"):
            finished_src = capture_source(definition["cwd"])
            src["finished"] = finished_src
            if "submitted" in src:
                src["changed_during_run"] = source_changed(
                    src["submitted"], finished_src
                )

        store.update_swarm(
            swarm_id,
            state=final_state,
            finished=time.time(),
            reason=reason,
            accounting=acc,
            patches=patches,
            source=src,
        )
    except SandboxApiError as err:
        state = "uncertain" if err.outcome_unknown else "failed"
        store.update_swarm(
            swarm_id,
            state=state,
            finished=time.time(),
            reason="Managed coding swarm error ({}): {}".format(
                err.code, err.message[:500]
            ),
        )
    except Exception as exc:
        store.update_swarm(
            swarm_id,
            state="failed",
            finished=time.time(),
            reason="Coding swarm controller error: " + str(exc)[:500],
        )
    finally:
        if base_sandbox_id:
            try:
                client.stop_sandbox(base_sandbox_id)
            except SandboxApiError:
                pass
        elif client.api_key:
            swarm_builds._sweep_session_orphans(client, session_id)


def run_fleet_swarm_body(store, client, swarm_id, poll_interval=2.5):
    """Execute a ``mode='fleet'`` multi-repo coding + Cloud Rust build fan-out."""
    from . import swarm_builds

    swarm = store.get_swarm(swarm_id)
    definition = swarm["definition"]
    repos = definition["repos"]
    max_parallel = max(1, min(int(definition.get("max_parallel_repos", 4)), len(repos)))

    store.update_swarm(swarm_id, state="running", started=time.time())
    children_map: Dict[str, Dict[str, Any]] = {}
    all_patches: List[Dict[str, Any]] = []
    outcomes: Dict[str, str] = {}

    def _run_one_repo(repo_entry):
        rid = repo_entry["id"]
        kind = repo_entry["kind"]
        if store.is_cancel_requested(swarm_id):
            store.update_worker(
                swarm_id,
                rid,
                state="cancelled",
                finished=time.time(),
                reason="Fleet cancelled before start",
            )
            return rid, "cancelled", None, []

        store.update_worker(swarm_id, rid, state="running", started=time.time())
        child_spec = dict(repo_entry["child_spec"])
        child_spec["parent_swarm_id"] = swarm_id
        if kind in ("code", "code+rust"):
            child_id = create_code_swarm(store, child_spec)
        else:
            child_id = swarm_builds.create_build_swarm(store, child_spec)

        # Record child handle immediately so cancel/reconcile can always locate it
        store.update_worker(
            swarm_id,
            rid,
            sandbox_id=child_id,
            diagnostics=dict(
                child_swarm_id=child_id,
                kind=kind,
                cwd=repo_entry["cwd"],
                summary="running child swarm " + child_id,
            ),
        )
        swarm_builds.control(
            child_id,
            client=client,
            poll_interval=poll_interval,
            state_root=store.root,
        )
        child = store.get_swarm(child_id)
        child_acc = child.get("accounting") or {}
        rust_ver = child_acc.get("rust_verification")
        child_patches = []
        for p in child.get("patches") or []:
            enriched = dict(p)
            enriched["repo_id"] = rid
            enriched["repo_cwd"] = repo_entry["cwd"]
            enriched["child_swarm_id"] = child_id
            child_patches.append(enriched)

        summary_parts = ["child={} ({})".format(child_id, child["state"])]
        if child_patches:
            summary_parts.append("{} patch(es)".format(len(child_patches)))
        if isinstance(rust_ver, dict):
            summary_parts.append(
                "rust={} ({})".format(
                    rust_ver.get("swarm_id", "?"), rust_ver.get("state", "?")
                )
            )
        worker_state = (
            child["state"] if child["state"] in WORKER_TERMINAL else "uncertain"
        )
        store.update_worker(
            swarm_id,
            rid,
            state=worker_state,
            exit_code=0 if worker_state == "succeeded" else 1,
            finished=time.time(),
            reason=child.get("reason") or "",
            diagnostics=dict(
                child_swarm_id=child_id,
                kind=kind,
                cwd=repo_entry["cwd"],
                patch_count=len(child_patches),
                rust_verification=rust_ver,
                summary=", ".join(summary_parts),
            ),
        )
        child_info = dict(
            repo_id=rid,
            cwd=repo_entry["cwd"],
            kind=kind,
            swarm_id=child_id,
            state=child["state"],
            patch_count=len(child_patches),
            rust_verify_swarm_id=child_acc.get("rust_verify_swarm_id"),
            rust_verify_state=(rust_ver or {}).get("state")
            if isinstance(rust_ver, dict)
            else None,
        )
        return rid, worker_state, child_info, child_patches

    try:
        with ThreadPoolExecutor(max_workers=max_parallel) as pool:
            futs = {pool.submit(_run_one_repo, r): r["id"] for r in repos}
            for fut in as_completed(futs):
                rid = futs[fut]
                try:
                    _, state, info, patches = fut.result()
                    outcomes[rid] = state
                    if info:
                        children_map[rid] = info
                    all_patches.extend(patches)
                except Exception as exc:
                    outcomes[rid] = "failed"
                    store.update_worker(
                        swarm_id,
                        rid,
                        state="failed",
                        finished=time.time(),
                        reason="Fleet repo error: " + str(exc)[:400],
                    )

        states = list(outcomes.values())
        if any(s == "uncertain" for s in states):
            final_state = "uncertain"
            reason = (
                "One or more fleet repo swarms ended uncertain; inspect and reconcile"
            )
        elif store.is_cancel_requested(swarm_id) or any(
            s == "cancelled" for s in states
        ):
            final_state = "cancelled"
            reason = "Fleet cancelled"
        elif states and all(s == "succeeded" for s in states):
            final_state = "succeeded"
            reason = ""
        else:
            final_state = "failed"
            bad = [rid for rid, st in outcomes.items() if st != "succeeded"]
            reason = "Failed fleet repos: " + ", ".join(bad[:8])

        row = store.get_swarm(swarm_id)
        acc = dict(row.get("accounting") or {})
        acc["children"] = children_map
        acc["fleet_summary"] = dict(
            total_repos=len(repos),
            succeeded=sum(1 for s in states if s == "succeeded"),
            failed=sum(1 for s in states if s == "failed"),
            cancelled=sum(1 for s in states if s == "cancelled"),
            uncertain=sum(1 for s in states if s == "uncertain"),
            total_patches=len(all_patches),
        )
        store.update_swarm(
            swarm_id,
            state=final_state,
            finished=time.time(),
            reason=reason,
            accounting=acc,
            patches=all_patches,
        )
    except Exception as exc:
        store.update_swarm(
            swarm_id,
            state="failed",
            finished=time.time(),
            reason="Fleet controller error: " + str(exc)[:500],
        )


# ---------------------------------------------------------------------------
# Read-Only Patch Inspection + Explicit Live Swarm Control (Steer / Approve / PR)
# ---------------------------------------------------------------------------


def inspect_swarm_patches(
    store,
    swarm_id,
    check=False,
    save_dir=None,
    include_diff=False,
    worker_id=None,
    max_lines=200,
):
    """Inspect collected patches for a coding/fix/fleet swarm (never mutates local checkout).

    When ``check=True``, runs strictly read-only ``git apply --check`` against
    each patch's target repository so the operator sees cleanliness before ever
    deciding to apply a patch manually. When ``include_diff=True``, includes a
    bounded read-only unified diff preview (marked ``untrusted_output=True``).
    """
    with store.read_snapshot():
        row = store.get_swarm(swarm_id)
    patches = [dict(p) for p in (row.get("patches") or [])]
    if worker_id:
        wanted = str(worker_id).strip()
        patches = [p for p in patches if str(p.get("worker_id") or "") == wanted]

    dest_dir = None
    if save_dir and patches:
        dest_dir = Path(save_dir).expanduser().resolve()
        dest_dir.mkdir(parents=True, exist_ok=True)

    line_cap = max(1, min(2000, int(max_lines or 200)))
    byte_cap = 32 * 1024

    clean_count = 0
    conflict_count = 0
    for entry in patches:
        src = Path(str(entry.get("local_path") or ""))
        exists = src.is_file()
        entry["exists"] = exists
        if dest_dir is not None and exists:
            prefix = (entry["repo_id"] + "-") if entry.get("repo_id") else ""
            copied = dest_dir / (prefix + src.name)
            shutil.copy2(str(src), str(copied))
            entry["saved_to"] = str(copied)
        if include_diff and exists:
            raw_bytes = src.read_bytes()
            truncated_bytes = len(raw_bytes) > byte_cap
            decoded = raw_bytes[:byte_cap].decode("utf-8", errors="replace")
            all_lines = decoded.splitlines()
            truncated_lines = len(all_lines) > line_cap
            entry["diff"] = "\n".join(all_lines[:line_cap])
            entry["diff_total_lines"] = len(
                raw_bytes.decode("utf-8", errors="replace").splitlines()
            )
            entry["diff_truncated"] = bool(truncated_bytes or truncated_lines)
        if check and exists:
            target_cwd = entry.get("repo_cwd") or row["cwd"]
            if Path(target_cwd).is_dir():
                proc = subprocess.run(
                    ["git", "-C", str(target_cwd), "apply", "--check", str(src)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=30,
                )
                ok = proc.returncode == 0
                entry["clean_apply"] = ok
                if ok:
                    clean_count += 1
                else:
                    conflict_count += 1
                    entry["check_error"] = (
                        proc.stderr or proc.stdout or "git apply --check failed"
                    ).strip()[:500]
            else:
                entry["clean_apply"] = False
                conflict_count += 1
                entry["check_error"] = "Repository directory not found: " + str(
                    target_cwd
                )

    result: Dict[str, Any] = dict(
        swarm_id=swarm_id,
        mode=row["mode"],
        cwd=row["cwd"],
        count=len(patches),
        patches=patches,
        note="Patches are never auto-applied. Review and run `git apply <patch-file>` explicitly.",
    )
    if include_diff:
        result["untrusted_output"] = True
    if check:
        result["check_summary"] = dict(
            checked=clean_count + conflict_count,
            clean=clean_count,
            conflicts=conflict_count,
        )
    return result


def _md_cell(value, max_chars=None):
    """Sanitize arbitrary text for a single-line GitHub-Flavored Markdown table cell."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if max_chars is not None and len(text) > max_chars:
        text = text[: max(1, max_chars - 3)].rstrip() + "..."
    return text.replace("|", "\\|")


def build_swarm_report(
    store,
    swarm_id,
    check_patches=False,
    include_remote=False,
    client=None,
):
    """Build a read-only structured JSON + Markdown run report for any swarm mode.

    Works across ``build``, ``code`` (managed or direct), ``fix``, and ``fleet``
    swarms without initializing or mutating local state.
    """
    with store.read_snapshot():
        row = store.get_swarm(swarm_id)

    acc = row.get("accounting") or {}
    definition = row.get("definition") or {}
    workers = list(row.get("workers") or [])
    patch_info = inspect_swarm_patches(store, swarm_id, check=bool(check_patches))

    remote_report = None
    remote_error = None
    managed_id = str(row.get("managed_swarm_id") or "").strip()
    if include_remote and managed_id:
        try:
            sb_client = client or SandboxClient(base_url=definition.get("base_url"))
            remote_report = sb_client.get_managed_swarm_report(managed_id, fmt="json")
        except SandboxApiError as err:
            remote_error = str(err)[:400]

    md: List[str] = [
        "# Cloud Swarm Report: `{}` ({})".format(row["id"], _md_cell(row["name"])),
        "",
        "| Field | Value |",
        "| --- | --- |",
        "| Mode | `{}`{} |".format(
            row["mode"],
            (
                " (`execution_mode={}`)".format(acc["execution_mode"])
                if acc.get("execution_mode")
                else ""
            ),
        ),
        "| State | **{}** |".format(row["state"]),
        "| Elapsed | {:.2f}s |".format(float(row.get("elapsed_seconds") or 0.0)),
        "| Repository | `{}` |".format(_md_cell(row["cwd"])),
        "| Local Reservations | **0 CPU slots / 0 GiB RAM** |",
        "| Cloud Sizing | {} worker(s) x {} vCPU / {} |".format(
            acc.get("cloud_workers", row.get("worker_total", len(workers))),
            acc.get("cloud_vcpus_per_worker", definition.get("cpus", "?")),
            acc.get("cloud_memory_per_worker", definition.get("memory", "?")),
        ),
    ]
    sync_mode = str(acc.get("sync_mode") or "").strip()
    sync_bytes = int(acc.get("sync_bytes") or 0)
    if sync_mode and sync_mode != "pending":
        sync_label = "`{}` ({:,} B)".format(_md_cell(sync_mode), sync_bytes)
        if acc.get("forked") and acc.get("base_snapshot_id"):
            sync_label += " / CSI CoW `{}`".format(_md_cell(acc["base_snapshot_id"]))
        md.append("| Workspace Sync | {} |".format(sync_label))
    elif acc.get("forked") and acc.get("base_snapshot_id"):
        md.append(
            "| Workspace Sync | CSI CoW `{}` |".format(
                _md_cell(acc["base_snapshot_id"])
            )
        )
    if acc.get("provider"):
        md.append("| Coding Provider | `{}` |".format(_md_cell(acc["provider"])))
    if acc.get("preset"):
        md.append("| Preset | `{}` |".format(_md_cell(acc["preset"])))
    if acc.get("inference_providers"):
        md.append(
            "| Inference Gateway | `{}` (zero raw keys in pod) |".format(
                _md_cell(", ".join(str(p) for p in acc["inference_providers"]))
            )
        )
    if managed_id:
        md.append("| Remote Managed Swarm | `{}` |".format(_md_cell(managed_id)))
    if row.get("reason"):
        md.append("| Reason | {} |".format(_md_cell(row["reason"], max_chars=400)))

    if workers:
        md.extend(
            [
                "",
                "## Workers ({})".format(len(workers)),
                "",
                "| Wave | Worker | State | Exit | Elapsed | Summary |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for w in workers:
            diag = w.get("diagnostics") or {}
            summary = (
                _md_cell(diag.get("summary") or w.get("reason") or "-", max_chars=120)
                or "-"
            )
            exit_str = "-" if w.get("exit_code") is None else str(w["exit_code"])
            md.append(
                "| {} | `{}` | {} | {} | {:.1f}s | {} |".format(
                    w.get("wave", 0),
                    _md_cell(w["worker_id"]),
                    w["state"],
                    exit_str,
                    float(w.get("elapsed_seconds") or 0.0),
                    summary,
                )
            )

    rust_ver = acc.get("rust_verification")
    if isinstance(rust_ver, dict):
        md.extend(["", "## Cloud Rust Patch Verification (`sandbox-rust`)", ""])
        if rust_ver.get("strategy") == "per_worker" and isinstance(
            rust_ver.get("per_worker"), dict
        ):
            md.append(
                "- Strategy: `per_worker` ({}/{} verified, aggregate state: **{}**)".format(
                    rust_ver.get("patches_verified", 0),
                    rust_ver.get("patches_total", len(rust_ver["per_worker"])),
                    rust_ver.get("state", "?"),
                )
            )
            for wid, entry in sorted(rust_ver["per_worker"].items()):
                md.append(
                    "  - `{}` -> `{}` (**{}**)".format(
                        wid, entry.get("swarm_id", "?"), entry.get("state", "?")
                    )
                )
        else:
            md.append(
                "- Strategy: `combined` | Rust Swarm: `{}` | State: **{}** | Patches verified: {}".format(
                    rust_ver.get("swarm_id", "?"),
                    rust_ver.get("state", "?"),
                    rust_ver.get("patches_verified", 0),
                )
            )

    if isinstance(acc.get("fleet_summary"), dict):
        fs = acc["fleet_summary"]
        md.extend(
            [
                "",
                "## Multi-Repo Fleet Summary",
                "",
                "- Total repos: {} ({} succeeded, {} failed, {} cancelled, {} uncertain)".format(
                    fs.get("total_repos", 0),
                    fs.get("succeeded", 0),
                    fs.get("failed", 0),
                    fs.get("cancelled", 0),
                    fs.get("uncertain", 0),
                ),
                "- Total patches collected: {}".format(fs.get("total_patches", 0)),
            ]
        )

    patches = patch_info["patches"]
    if patches:
        md.extend(
            [
                "",
                "## Collected Patches ({})".format(len(patches)),
                "",
                "| Worker | Files | Lines | Size | SHA-256 | Local Check | Path |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for p in patches:
            files_str = ", ".join(p.get("files") or [])[:80] or "-"
            lines_str = "+{}/-{}".format(
                int(p.get("lines_added") or 0), int(p.get("lines_removed") or 0)
            )
            if "clean_apply" in p:
                check_str = "CLEAN" if p["clean_apply"] else "CONFLICT"
            else:
                check_str = "not checked"
            label = (
                "{}:{}".format(p["repo_id"], p["worker_id"])
                if p.get("repo_id")
                else p["worker_id"]
            )
            md.append(
                "| `{}` | `{}` | {} | {} B | `{}` | {} | `{}` |".format(
                    _md_cell(label),
                    _md_cell(files_str, max_chars=80) or "-",
                    lines_str,
                    p.get("bytes", 0),
                    str(p.get("sha256") or "")[:12],
                    check_str,
                    _md_cell(p.get("local_path", "")),
                )
            )
        md.extend(
            [
                "",
                "> Patches are never auto-applied. Preview diffs with "
                "`buildr swarm patches {} --check --diff` before running `git apply <patch-file>`.".format(
                    swarm_id
                ),
            ]
        )

    if remote_error:
        md.extend(["", "> Remote report fetch note: " + _md_cell(remote_error)])

    markdown = "\n".join(md) + "\n"
    report: Dict[str, Any] = dict(
        swarm_id=row["id"],
        name=row["name"],
        mode=row["mode"],
        execution_mode=acc.get("execution_mode"),
        state=row["state"],
        complete=row["complete"],
        elapsed_seconds=row.get("elapsed_seconds", 0.0),
        cwd=row["cwd"],
        local_reservations=row["local_reservations"],
        sync_mode=sync_mode or None,
        sync_bytes=sync_bytes,
        base_snapshot_id=acc.get("base_snapshot_id"),
        forked=bool(acc.get("forked")) if "forked" in acc else None,
        worker_counts=row["worker_counts"],
        worker_total=row["worker_total"],
        workers=[
            dict(
                worker_id=w["worker_id"],
                wave=w.get("wave", 0),
                state=w["state"],
                exit_code=w.get("exit_code"),
                elapsed_seconds=w.get("elapsed_seconds", 0.0),
                summary=(w.get("diagnostics") or {}).get("summary")
                or w.get("reason")
                or "",
            )
            for w in workers
        ],
        patches=patch_info,
        rust_verification=rust_ver if isinstance(rust_ver, dict) else None,
        fleet_summary=acc.get("fleet_summary"),
        inference_providers=acc.get("inference_providers") or [],
        managed_swarm_id=managed_id or None,
        reason=row.get("reason") or "",
        markdown=markdown,
    )
    if remote_report is not None:
        report["remote_report"] = remote_report
    if remote_error is not None:
        report["remote_report_error"] = remote_error
    return report


def _require_managed_swarm(store, swarm_id, client=None):
    row = store.get_swarm(swarm_id)
    if row["mode"] not in ("code", "fix"):
        raise ValueError(
            "Swarm {} has mode '{}' (expected 'code' or 'fix')".format(
                swarm_id, row["mode"]
            )
        )
    managed_id = str(row.get("managed_swarm_id") or "").strip()
    if not managed_id:
        if (row.get("definition") or {}).get("execution_mode") == "direct":
            raise ValueError(
                "Swarm {} uses direct sandbox execution without a remote Managed Swarm ID; "
                "inspect patches with `buildr swarm patches {} --check`, apply explicitly with `git apply`, "
                "and open a PR with `gh pr create`".format(swarm_id, swarm_id)
            )
        raise ValueError(
            "Swarm {} does not have a remote Managed Swarm ID yet (state={})".format(
                swarm_id, row["state"]
            )
        )
    definition = row.get("definition") or {}
    sandbox_client = client or SandboxClient(base_url=definition.get("base_url"))
    return row, managed_id, sandbox_client


def steer_swarm(store, swarm_id, message, worker_id=None, client=None):
    """Inject live steering instructions into a running coding or fix swarm."""
    msg = str(message or "").strip()
    if not msg or len(msg) > 10000:
        raise ValueError("Steering message must be 1 to 10000 characters")
    row = store.get_swarm(swarm_id)
    definition = row.get("definition") or {}
    if (
        row["mode"] == "code"
        and not row.get("managed_swarm_id")
        and definition.get("execution_mode") == "direct"
    ):
        sandbox_client = client or SandboxClient(base_url=definition.get("base_url"))
        target_sandboxes = []
        for w in row.get("workers") or []:
            if worker_id and w.get("worker_id") != worker_id:
                continue
            sb_id = w.get("sandbox_id")
            if sb_id and w.get("state") == "running" and sb_id not in target_sandboxes:
                target_sandboxes.append(sb_id)
        acc = dict(row.get("accounting") or {})
        history = list(acc.get("steering_history") or [])
        history.append(dict(at=time.time(), worker_id=worker_id, message=msg[:500]))
        acc["steering_history"] = history[-20:]
        steering_md = (
            "\n".join(
                "{}. {}".format(i + 1, item["message"])
                for i, item in enumerate(history[-20:])
            )
            + "\n"
        )
        updated_sandboxes = []
        for sb_id in target_sandboxes:
            sandbox_client.write_files(
                sb_id,
                [
                    dict(
                        path="/workspace/.stateset/swarm-steering.md",
                        content=steering_md.encode("utf-8"),
                    ),
                    dict(
                        path="/workspace/.stateset/swarm-steering-latest.txt",
                        content=(msg + "\n").encode("utf-8"),
                    ),
                ],
            )
            updated_sandboxes.append(sb_id)
        store.update_swarm(swarm_id, accounting=acc)
        return dict(
            swarm_id=swarm_id,
            execution_mode="direct",
            steered=True,
            worker_id=worker_id,
            updated_sandboxes=updated_sandboxes,
        )

    row, managed_id, sandbox_client = _require_managed_swarm(
        store, swarm_id, client=client
    )
    remote = sandbox_client.steer_managed_swarm(managed_id, msg, worker_id=worker_id)
    acc = dict(row.get("accounting") or {})
    history = list(acc.get("steering_history") or [])
    history.append(
        dict(
            at=time.time(),
            worker_id=worker_id,
            message=msg[:500],
        )
    )
    acc["steering_history"] = history[-20:]
    store.update_swarm(swarm_id, accounting=acc)
    return dict(
        swarm_id=swarm_id,
        managed_swarm_id=managed_id,
        steered=True,
        worker_id=worker_id,
        remote_status=remote.get("status"),
    )


def approve_swarm_wave(store, swarm_id, steering_prompt=None, client=None):
    """Approve a paused human-in-the-loop wave gate in a running coding swarm."""
    prompt = str(steering_prompt).strip() if steering_prompt else None
    if prompt and len(prompt) > 10000:
        raise ValueError("steering_prompt must be at most 10000 characters")
    row, managed_id, sandbox_client = _require_managed_swarm(
        store, swarm_id, client=client
    )
    remote = sandbox_client.approve_managed_swarm(managed_id, steering_prompt=prompt)
    acc = dict(row.get("accounting") or {})
    acc["awaiting_approval"] = False
    approvals = list(acc.get("approved_waves") or [])
    approvals.append(
        dict(at=time.time(), steering_prompt=(prompt[:500] if prompt else None))
    )
    acc["approved_waves"] = approvals[-20:]
    store.update_swarm(swarm_id, accounting=acc, reason="")
    return dict(
        swarm_id=swarm_id,
        managed_swarm_id=managed_id,
        approved=True,
        remote_status=remote.get("status"),
    )


def create_swarm_pr(store, swarm_id, options=None, client=None):
    """Explicitly create a GitHub (draft) pull request from a coding/fix swarm's patches."""
    row, managed_id, sandbox_client = _require_managed_swarm(
        store, swarm_id, client=client
    )
    opts = dict(options or {})
    if "draft" not in opts:
        opts["draft"] = True
    pr = sandbox_client.create_managed_swarm_pr(managed_id, opts)
    acc = dict(row.get("accounting") or {})
    acc["pull_request"] = pr
    store.update_swarm(swarm_id, accounting=acc)
    return dict(
        swarm_id=swarm_id,
        managed_swarm_id=managed_id,
        pull_request=pr,
    )
