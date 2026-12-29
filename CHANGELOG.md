# Changelog

## 0.31.2 — 2026-12-29

- Added 6th Rex action `buildr_swarm_report` (`Buildr: Swarm Report & Diff Preview`)
  to `buildr swarm rex init-lua` and `docs/rex-swarms.lua` to open executive
  reports (`buildr swarm report <ID> --check-patches`) or bounded diff previews
  (`buildr swarm patches <ID> --check --diff`) directly in a Rex split.
- Surfaced coding swarm workspace sync (`sync_mode`, `sync_bytes`) and CSI CoW
  fork metadata (`base_snapshot_id`) inside TUI View 16 and `buildr swarm get`
  (`format_swarm_lines`).

## 0.31.1 — 2026-12-29

- Fixed managed coding & fix swarm worker log capture (`_sync_managed_workers`)
  to read StateSet Sandbox controller `output` and `error` log fields (in
  addition to legacy `logs`/`stdout`/`text`), so `buildr swarm logs <ID>` and
  TUI log panes always surface real remote worker output and failure reasons.
- Parsed remote ISO-8601 worker timestamps (`started_at`, `completed_at`,
  `duration_ms`, Python 3.8+ compatible) and synced worker telemetry (`summary`,
  `provider`, `model`, `attempts`, `tokens`, `cost_usd`) into worker records
  and `diagnostics`.
- Recorded workspace sync accounting (`sync_mode`, `sync_bytes`) and CSI CoW
  fork metadata (`base_snapshot_id`, `forked`) across managed coding, managed
  fix, and direct coding swarms.
- Sanitized newlines and pipe characters (`|`) inside `buildr swarm report`
  Markdown table cells so multiline errors and worker summaries always render
  valid GitHub-Flavored Markdown tables, and added a `Workspace Sync` row.

## 0.31.0 — 2026-12-29

- Added read-only executive run reporting across all swarm modes (`build`,
  `code`, `fix`, `fleet`): CLI `buildr swarm report <SWARM_ID>` (`--format
  markdown|json`, `--check-patches`, `--include-remote`, `--output`) and MCP
  `buildr_swarm_report` (24th unified tool in `buildr mcp serve --profile swarm`).
- Added bounded read-only unified diff preview to `buildr swarm patches`
  (`--diff`, `--worker`, `--max-lines`) and MCP `buildr_swarm_patches`
  (`include_diff=true`, `worker_id`, `max_lines`, marked `untrusted_output: true`)
  so operators and agents can review exact diffs before running `git apply`.

## 0.30.1 — 2026-12-29

- Forward validated `inference` gateway configuration onto server-side Managed
  Swarm creation requests (`POST /api/v1/swarms`) in addition to direct cloud
  sandbox creation (`POST /api/v1/sandbox`), achieving full zero-key-in-pod
  LLM gateway parity across both `--execution-mode managed` and `--direct`.

## 0.30.0 — 2026-12-29

- Added **zero-key-in-pod LLM Inference Gateway** support (`inference`) for
  coding swarms and multi-repo fleets (`--inference anthropic|openai|both`,
  `--inference-secret`, `--max-output-tokens-per-hour` on `buildr swarm code`,
  `buildr swarm fanout`, `buildr swarm fleet`, and MCP `inference` object on
  `buildr_swarm_code_plan`, `buildr_swarm_code`, `buildr_swarm_fleet`).
  Forwards `inference` onto cloud sandbox creation payloads so provider API keys
  never enter sandbox pod environments, and displays `mode=direct` and
  `inference=...` in `buildr swarm show` / View 16 TUI.
- Upgraded Rex integration ([docs/rex-swarms.lua](docs/rex-swarms.lua) &
  `buildr swarm rex init-lua`) to 5 validated palette actions: added
  `buildr_swarm_verify_patches` and extended `buildr_code_fanout` with optional
  `execution_mode`, `inference`, and `rust_verify_strategy` arguments.
- Added end-to-end [Getting Started Guide](docs/GETTING_STARTED_SWARMS.md) for
  Cloud Rust builds, AI coding swarms, multi-repo fleets, MCP, and Rex.

## 0.29.1 — 2026-12-28

- Fix direct cloud coding launcher (`execution_mode="direct"`) to stage
  `launcher.sh` via base64 `/files` and invoke `["bash", "<run_rel>/launcher.sh"]`
  rather than passing multiline scripts in `POST /sandbox/:id/processes`
  arguments (which StateSet Sandbox rejects for control characters), and invoke
  `agy` with `--mode "${AGY_MODE:-auto}" --print="$(cat "$prompt_file")"` to
  match the live `agy` CLI contract.

## 0.29.0 — 2026-12-28

- Added **Direct Cloud Sandbox Coding Engine** (`execution_mode="direct"` /
  CLI `--direct` / `--execution-mode direct`) for `buildr swarm code`,
  `buildr swarm fanout`, `buildr swarm fleet`, and MCP `buildr_swarm_code` /
  `buildr_swarm_fleet`: fans out AI coding agents (`agy`, `claude-code`,
  `codex`, `gemini-cli`, `opencode`) wave-by-wave directly across isolated
  StateSet Sandboxes via base64 `/files` staging and supervised `/processes`,
  with CSI CoW base snapshots (falling back to parallel ephemeral sandboxes),
  verify-fix-retry oracle loops, live steering, clean unified git diff patch
  fan-in (excluding `.stateset/` and `.buildr/`), and closed-loop
  `sandbox-rust` patch verification (`0` local CPU/RAM slots).
- Expanded `buildr mcp serve --profile swarm` to **23 unified tools** by adding
  `buildr_swarm_pr` (explicit opt-in draft PR creation from a completed Managed
  Coding or Fix Swarm, never auto-retried) and exposing `execution_mode` on
  `buildr_swarm_code_plan`, `buildr_swarm_code`, and `buildr_swarm_fleet`.

## 0.28.2 — 2026-12-28

- Default durable base sandbox `workspace_size` for Managed Coding Swarms
  (`mode="code"`) and Mode 2 Fix Swarms (`mode="fix"`) to `10Gi` (matching the
  StateSet Sandbox Managed Swarm CSI fork PVC size so PD-CSI volume snapshot
  restores never stall with `requested storage 10Gi < snapshot restoreSize
  20Gi`). Mode 1 Rust build swarms keep their `20Gi` default.

## 0.28.1 — 2026-12-28

- Fix default cloud template selection for `mode="code"` AI coding swarms on
  Rust repositories: select the coding provider's template (`agy` ->
  `sandbox-agy`, `claude-code` -> `sandbox-claude`, others -> `base`) unless
  `--template` / `--image` is explicitly overridden, keeping coding agent
  sandboxes cleanly separated from `sandbox-rust` verification sandboxes
  (`auto_verify_rust` / `buildr swarm verify`).

## 0.28.0 — 2026-12-28

- Add unified **AI Coding Swarms** (`mode="code"`), **Closed-Loop Cloud Rust
  Patch Verification** (`mode="build"` with `patch_files` / `auto_verify_rust`),
  and **Multi-Repo Fleets** (`mode="fleet"`) orchestrated over StateSet Sandbox
  with zero local CPU/RAM reservations (`agent_builds/coding_swarms.py`):
  - Fan out parallel coding agents (`agy`, `claude-code`, `codex`, `gemini-cli`,
    `opencode`) via 6 built-in presets, repeatable `--subtask` / `--role` /
    `--worker` specs, or JSON DAG manifests (`--tasks-file`), uploading dirty
    local trees through `.buildrignore`-filtered CSI base snapshots with hard
    USD/token budgets, wave approval gates, live steering, and unified git
    patch collection (never auto-mutating the local checkout).
  - Verify collected patches inside isolated `sandbox-rust` pods (`combined` or
    `per_worker` parallel fan-out strategies, with warm demand pools, CSI CoW
    caches, `cargo-nextest`, and `sccache`) plus read-only local cleanliness
    checks (`buildr swarm patches <id> --check` via `git apply --check`).
  - Fan out `code`, `build`, or `code+rust` swarms across 1–16 repositories
    under one aggregate fleet handle (`buildr swarm fleet` and one-command
    `buildr swarm fanout`) with `max_parallel_repos`, `fleet_budget_usd`
    enforcement, aggregated patches, and cascading cancel/reconcile.

- Expand the unified MCP server (`buildr mcp serve --profile swarm`) to 22
  tools across StateSet Sandbox and Buildr (`buildr_swarm_doctor`,
  `buildr_swarm_presets`, `buildr_swarm_code_plan`, `buildr_swarm_code`,
  `buildr_swarm_fleet`, `buildr_swarm_verify`, `buildr_swarm_patches`,
  `buildr_swarm_steer`, `buildr_swarm_approve`, `buildr_swarm_rex_status`, and
  explicit `buildr_swarm_rex_open`), with durable `request_key` idempotency and
  `buildr mcp config` (`--client json|agy|claude-code|codex|cursor`, optional
  `--include-sandbox-mcp`).

- Add first-class **Rex** multiplexer integration (`agent_builds/rex.py`,
  `buildr swarm rex status|dashboard|watch|init-lua`, opt-in `--rex` /
  `--rex-split` launch flags, `buildr tui --view swarms`, TUI View 16 live
  wave-gate approval with `a`, and `docs/rex-swarms.lua` palette actions).

## 0.27.3 — 2026-12-25

- Add read-only live Cloud Warm Pool visibility (`GET /api/v1/pool/overview`)
  via `SandboxClient.pool_overview()`, surfaced in `buildr swarm doctor` (text
  and JSON, gracefully omitted on controllers without the endpoint) and in TUI
  View 16 (`Cloud swarms`, polled asynchronously every 15s only while open in
  full view; zero state initialization and zero network calls when
  unauthenticated).

- Add opt-in `cargo-nextest` (`--test-runner cargo|nextest|auto`, default
  `cargo`) and `sccache` (`--sccache off|auto|on`, default `off`) support
  across CLI, MCP (`buildr_swarm_plan` / `buildr_swarm_submit`), and the
  bundled `rust-build-swarm` skill: detects installed pod binaries during
  workspace sync with zero extra HTTP round-trips, upgrades `cargo test` to
  `cargo nextest run` in `auto` mode (preserving `cargo test` for `--doc`),
  parses `cargo-nextest` `FAIL`/`TIMEOUT`/`LEAK` and `Summary` output in
  structured diagnostics, configures `RUSTC_WRAPPER=sccache` /
  `SCCACHE_DIR=/workspace/.cache/sccache` / `CARGO_INCREMENTAL=0` when
  enabled, and surfaces active toolchain accelerators in `format_swarm_lines`.

## 0.27.2 — 2026-12-22

- Surface cloud swarm `session_id`, resolved Mode 2 `cloud_image`, LLM
  `budget` (`spent_usd` / `max_usd` / `spent_tokens`), active/stopped
  `orphaned_sandboxes` alerts with explicit `buildr swarm cancel` guidance, and
  cache/provisioning fallback notes in human-readable CLI output and TUI
  View 16 (`format_swarm_lines`).

- Document `.buildrignore` filtering and `session_id` orphan recovery in the
  bundled `rust-build-swarm` agent skill.

## 0.27.1 — 2026-12-22

- Support `.buildrignore` in the Rust workspace root across clean archives,
  incremental git-delta sync, and non-git workspaces (directory rules, globs,
  `**/`, and `!` negation) so polyglot monorepos skip large non-Rust directories
  without modifying `.gitignore`.

- Tag every cloud sandbox created by a swarm with a deterministic UUIDv5
  `session_id` and add `list_sandboxes` / `list_sandboxes_by_session` support so
  create-timeout orphan pods are swept automatically during provisioning and
  cleanup, surfaced read-only in `buildr swarm reconcile`, and explicitly
  stoppable via `buildr swarm cancel` (including after terminal `uncertain`
  states).

- Harden Mode 2 agentic fix swarms (`buildr swarm fix` / `buildr_swarm_fix`)
  based on live StateSet Sandbox runs: provision durable persistent base
  sandboxes for CSI `fork_from_base` snapshots (with clean fallback to
  `repo_url` when durable workspaces are disabled), auto-resolve the `rust`
  template's `sandbox-rust` image when `--image` is omitted, bound remote
  Managed Swarm polling with an explicit deadline that transitions to
  `uncertain` rather than hanging indefinitely, send `cancel_managed_swarm`
  once with a bounded grace window, and surface remote Managed Swarm `error`,
  `budget`, and `patches_summary` details in `reason` and `accounting`.

## 0.27.0 — 2026-12-21

- Add Cloud Rust Build Swarms (`buildr swarm ...` and 10 `buildr_swarm_*` MCP
  tools, plus `buildr mcp serve --profile swarm`) to offload Rust `check`,
  `clippy`, `test`, `build`, `verify`, and custom commands to parallel StateSet
  Sandbox cloud workers while reserving zero local workstation CPU/RAM slots.

- Add pure-Python Cargo workspace discovery (including nested subdirectory Rust
  workspaces), wave/bin-packing sharding, clean source archives, incremental
  `git diff --relative` dirty-tree delta sync, 3-tier CoW caching
  (`repo_cache` -> CSI `snapshot` with warmed-seed reuse -> `ephemeral`),
  graceful parallel pool degradation without leaked pods, read-only `429`/`5xx`
  poll backoff, automatic `rust-toolchain.toml` compatibility on read-only-root
  pods, SHA-256 artifact downloads, structured `rustc`/`cargo test` diagnostic
  parsing, non-retrying remote reconciliation, and optional Mode 2 agentic fix
  escalation that saves unified git patches without mutating the local checkout.

- Honor `STATESET_API_KEY`, `STATESET_BASE_URL` / `STATESET_API_URL`, and
  read-only fallback to the `stateset-sandbox` CLI profile
  (`~/.config/stateset-sandbox-nodejs/config.json`).

- Keep cloud swarm state in an isolated WAL store (`swarms.sqlite3`) so the
  live Buildr queue stays at `SCHEMA_VERSION=2`, add TUI View 16 (`Cloud
  swarms`) for Ghostty, Herdr, and tmux panes, and bundle an example
  `rust-build-swarm` MCP config and agent skill.

## 0.26.5 — 2026-10-20

- Recover empty job searches through discoverable browsing actions. Show compact
  next steps while retaining stale-snapshot and missing-queue context.

- Explicitly remember focus/table display layout with Shift+Z, independently of
  queue configuration. Shorten Jobs hints while retaining search and actions.

## 0.26.4 — 2026-10-20

- Read clipped menu explanations with Left/Right, keeping the chosen entry and
  search intact. Continuation markers no longer hide source characters.

- Keep view/action menus still during idle input waits. Navigation, search and
  resize repaint the menu; Ctrl+L explicitly redraws it.

- Wrap selected menu explanations into available rows, preserving target IDs,
  availability guidance and navigation. Mark context clipped in short panes.

- Discover views and reviewed actions through a searchable `:` menu, with explicit
  availability and existing confirmation flows. Toggle `z` to reclaim two rows
  for content while retaining global queue warnings and reservation totals.

## 0.26.3 — 2026-10-20

- Keep the recorded stage state ahead of long names in minimum-size panes while
  retaining exact log handles and snapshot freshness. Reuse the selected stage
  when resolving its header target instead of repeating selection scans.

- Jump between observed failed/lost plan stages with `[` and `]`, wrapping in
  recorded order without inferring native outcomes, opening logs, or retrying
  work. No matching stages preserves the current selection and reading position.

- Search loaded plans with `/`, preserving matching plan/stage selections and
  cached filtering. Keep snapshot uncertainty and no-match guidance visible in
  narrow panes without reading more plans or changing job-browser filters.

- Focus selected plan-stage evidence, wrap long commands/reasons, and page bounded
  details with PgUp/PgDn or Home/End. Retain the stage log shortcut and freshness
  while reading; preserve text position across resizing without extra queries.

- Select plan stages with Tab/Shift+Tab and open their exact recorded job logs,
  including in narrow panes. Preserve stage identity across refreshes and log
  round trips; discard obsolete lookups without submitting or retrying stages.

- Retain the reviewed prompt-context text across split resizing and temporary
  height clamping, without changing the captured snapshot or typed response.
  Keep the acceptance hint complete at the 40/41-column boundary.

- Reuse focused-log wrapping and search caches when accepted content is unchanged,
  retaining periodic file rechecks, freshness, clipping and error recovery.

- Fit queue blockers to narrow panes, retain stale warnings ahead of snapshot
  age, and expose partial shared-state disk limits without claiming all jobs block.

- Edit prompt text at the cursor with arrows, Home/End and Delete, using a
  bounded display window that respects wide-character terminal cells.

- Preserve the instruction and character position in help across split resizing
  and temporary height clamping, retaining cached wrapping and local search.

- Keep job details anchored to the inspected text across split resizing and
  hidden reads, reusing the shared report renderer and releasing hidden evidence.

- Distinguish loading, empty and unmatched diagnostic reports in the content area,
  keeping guidance outside evidence, row counts and search results.

- Filter loaded health, why, workbench and history report lines with literal `/`
  search. Show query/counts in narrow panes; preserve read errors, scope boundaries
  and cached rendering without changing job filters or reading more evidence.

- Keep report reading positions stable across pane resizing and temporary height
  clamping, including health, why, workbench, history and submission receipts.
  Explicit navigation replaces the anchor; idle rendering stays cached.

- Retain full and longer-window host stalls in workflow studies, with explicit
  reading counts, sampling gaps, bounded first samples and a final observation.
  Preserve existing fields and native/source verification requirements.

- Show host-wide partial and full I/O/memory stalls, with 10/60/300-second
  trends in diagnostics and a concise dashboard summary. Keep missing or invalid
  readings unknown, CPU full undefined, and observations separate from admission.

## 0.26.2 — 2026-10-19

- Distinguish loading, unavailable, confirmed empty and uncaptured focused-log
  snapshots in the content area, including minimum panes. Keep status messages
  outside captured output, search results and row counts.

- Periodically recheck focused log content even when file metadata is unchanged,
  matching the inline safeguard. End requests fresh bounded content immediately;
  held and hidden views still avoid reads and obsolete results stay discarded.

- Reveal the matching text when searching long wrapped log lines, including
  Unicode casefold expansions. Keep hits visible across resizing and use their
  actual position for next/previous navigation after manual scrolling. Retain
  matching-line counts and cached idle rendering.

- Keep held log inspection on the same logical text across narrow/wide pane
  resizing and temporary height clamping, without rereading output. Manual
  navigation replaces the anchor; search matches and live following retain
  their existing behavior.

- Add `b` in focused logs to return to their source view, retaining receipt and
  tool selection, inspected-job identity and history checkout. Direct jumps
  inside a log keep its original source; `l` still returns to jobs.

- Select individual submission receipts with Tab/Shift+Tab and open a confirmed
  job's log with Enter, without copying IDs or changing browser filters. Keep
  the overview, pinned receipt selection and unknown-outcome safeguards.

- Add repeatable native-terminal observations against an explicit baseline,
  with paired order, full/narrow panes, stalled reads, retained partial failures
  and source checks. CI verifies and retains the measurements without treating
  observed timings as a latency guarantee or coding-productivity result.

- Search dashboard help with `/`, preserving query and scroll position when
  reopening it. Add Home/End navigation and cache wrapping across idle frames.

## 0.26.1 — 2026-10-18

- Wait for the owned detached runner in the concurrent MCP submission test before
  removing its temporary queue, avoiding a race with queued fixture startup.

- Open logs by full job ID with `J` from any supported pane, independently of
  browser filters and history limits, with asynchronous lookup and visible errors.

- Show snapshot age and pending refreshes consistently in process and tool
  views, with a stale label when a retained snapshot ages beyond two refresh
  intervals, including supported narrow views.

- Open related plan-stage, group, watch-probe and blocker logs directly through
  a read-only lookup, independent of browser filters and its 200-row window.
  Keep the originating selection while loading, show failures without retrying,
  and discard abandoned navigation intents so late replies cannot steal focus.

- Refresh a focused log's job state independently of the bounded browser and
  held output, retaining labelled last-known state during slow or failed reads.
  Discard obsolete inspection results and errors across navigation or reopening
  a view, including A-to-B-to-A selections, without overlapping read workers.

- Confirm new-job and saved-task submissions from private receipts and read-only
  queue evidence instead of reporting success immediately after launch. Keep
  pending and uncertain attempts visible, retain diagnostics in a scrollable `U`
  submissions view, and never retry or cancel work when confirmation is missing.
  Preserve explicit detached receipts; publish reviewed-task plan handles before
  controller startup so a startup error does not hide the created plan.

- Move focused and inline log metadata/content reads into one bounded background
  channel. Keep navigation, resize, help and exit responsive during slow reads;
  discard results across selection, visibility and hold/search changes. Preserve
  cached output, literal search, rotation/truncation handling and the 64/256 KiB
  limits. Show loading/read errors and stale refreshes; skip inline reads when no
  output rows fit in the pane.

- Read jobs/settings, host metrics and global queue summaries independently in
  background workers; move selected evidence and remaining periodic tool reads
  off the keyboard loop. Paint during initial load, retain labelled stale
  snapshots, and show unknown totals instead of inferring global reservations
  from filtered rows. Keep monitoring read-only and initialize writable state
  only for deliberate actions; reload action-time configuration. Bound in-flight
  reads, suspend hidden/help work and supervise disk scans so exit stops only the
  owned scan worker and its descendants.

- Add a `w` wait inspector with observation freshness, reservation and disk
  shortfalls, host RAM and recorded blocker chains. Keep job/checkout inspections
  pinned through browser churn, including confirmation and log handoffs.
  Move health and workbench reports onto a shared single-flight read-only worker;
  cache and bound report wrapping, preserve scroll through hidden/loading states,
  and allow navigation/exit while a report is pending.

- Add a searchable `V` view picker with purpose descriptions, current-view and
  size/job requirements, keyboard paging, and resize-safe acceptance. Preserve
  following and held log state on cancellation. Selecting a view never dispatches
  actions; small panes show explicit requirements for full-pane tools. Fit
  footer hints to pane width so navigation and quit controls stay visible.

- Read dashboard history asynchronously on a read-only connection, refreshing
  only while visible. Add `H`, wrapped checkout/command text, narrow-pane
  line/page/Home/End navigation, cached formatting, and visible loading/stale
  errors. Keep shared action keys inactive in history and allow exit while a
  history read is pending.

- Build only the selected `run` command's argument definitions on common CLI
  launches; retain the same schema, help, validation and root command choices.
  Defer runner imports until arguments have been parsed.

- Add paired before/after runner studies using one frozen package/test workload,
  a pinned pre-telemetry runner and common controller instrumentation. Preserve
  native results, setup cost, CPU/RSS observations and interrupted evidence;
  withhold comparisons for incomplete or changed-source work.

- Reduce process-telemetry path overhead and expand descendant membership with
  an indexed traversal. Preserve PID/start identity and process-group rules,
  bound stat-file reads, and tolerate non-UTF-8 Linux process names. Add a paired
  comparison against the released sampler with matching counter evidence.

- Add opt-in paired Buildr package/TUI-test workloads using identical frozen
  private checkouts, verified wheel/source metadata and native stage outcomes.
  Compare direct launches, queued jobs and serial/parallel batches. Retain
  interrupted experiment evidence and refuse uncertain report reuse.

- Extract prompt editing from the dashboard event loop, preserving its resize,
  input, context and confirmation behavior.

## 0.26.0 — 2026-10-16

- Keep scrollable job/recipient context visible inside cancellation and
  announcement prompts. Bound and cache context wrapping, preserve input while
  paging, and label the context as a snapshot rather than live observations.

- Show complete questions and input controls in TUI prompts, preserve entered
  text through resizes, and require enough space before accepting an answer.
  Keep Esc cancellation available in tiny panes and handle unsupported cursors.

- Keep accepted jobs running when lifecycle/native-output readers close, without
  repeated broken writes or interpreter exit-code replacement. Preserve durable
  completion if later notification/reporting fails. Label TUI job exit codes
  accurately, including queue-generated timeout/cancellation results.

- Add opt-in `F` following of the first matching displayed job across refreshes.
  Pin selection on navigation or inspection, preserve following through table
  toggles/resize, and suspend it during help without changing queue state.

- Wrap selected job details in full and narrow panes, with page/Home/End
  navigation, row positions, job exit and checkout context. Cache formatted
  evidence and wrapping; label clipped oversized details explicitly.

- Focus the TUI browser on the selected checkout with `R`, and clear browsing
  filters with `C`. Compose repository focus with search/state filters, retain
  sort and selection, and keep global reservation totals visible.

- Cache the selected inline log tail and browser filtering/sorting between
  snapshot changes. Skip underlying log rendering during help. Bound inline
  reads even during file growth, reject FIFO/directory paths without blocking,
  refresh same-size rewrites and strip ANSI decoration from visible output.

- Defer periodic telemetry on a busy SQLite BEGIN, without retrying transaction
  bodies or interrupting native output handling. Commit final telemetry and
  the native outcome in one update, with contention and atomicity regressions.

- Add repeated native runner-loss acceptance across current and v0.24.2 runners.
  Verify live orphan locks/reservations, unrelated progress, explicit cancellation,
  unknown native outcomes and no duplicate execution. Retain independently
  checked CI reports, including failure evidence.

## 0.25.0 — 2026-10-16

- Avoid growing-set copies while scanning queued resource heads, and replace
  pairwise legacy-lock eligibility comparisons with a per-scan legacy-key set.
  Preserve FIFO, mixed-version lock draining, protected reserves and backfill
  policy; compare decisions with the released v0.24.2 scheduler.

- Decouple live execution control polling from output volume: refresh control
  rows approximately every 200 ms while continuing to drain ready output. Wake
  quiet jobs by the control deadline and re-read PID/start identity explicitly
  before termination. Retain native deadline guards and existing exit codes.

- Refresh the TUI job browser using bounded lightweight rows, without decoding
  every job's source evidence, batch results, telemetry or wait history. Read
  full details only for the selected job while visible; cache selected reads
  for one second and show read errors without stale details from another job.

- Keep running-job cancellation polls, cancellation transactions, and live
  reservation snapshots independent of source evidence, telemetry and batch
  payload size. Execution polls still read current PID/start identity and
  cancellation state; no scheduling, timeout or recovery policy changes.

- Expand the job browser into a table with Tab, using the pane height for more
  jobs and showing reservation and wait/run columns where space permits. Add
  local wait/runtime/repository sorting while retaining selected job identity;
  display ordering never changes scheduler admission priority.

- Find literal text in focused logs with case-insensitive matching, next/previous
  matching-line jumps, highlighting, and visible wrapped-row position. Search
  holds the bounded snapshot; clearing it does not pause or resume the queue.
- Keep typed text visible when prompt labels are wider than a narrow pane.

- Add focused, wrapped log browsing with explicit live/held output, scrolling,
  job pinning, bounded reads, ANSI cleanup and replacement/truncation handling.
  Holding output does not pause jobs or the shared queue.
- Sample the user process list only while its view is open.

## 0.24.2

- Serialize first-time SQLite WAL activation with schema bootstrap. Current
  writable opens only read journal mode and schema version under the short file
  lock; no journal-mode change or migration transaction is repeated.
- Add a deterministic lock-ownership regression guard for WAL activation after
  concurrent first opens exposed the race in the v0.24.1 tag gate. That beta
  remains unpublished; this release includes its TUI and admission improvements.

## 0.24.1

- Refresh job snapshots and host metrics once a second while retaining the
  200 ms keyboard loop; reuse a consistent read snapshot between refreshes.
- Add local TUI search by job, repository, command, wait reason or Herdr pane,
  with all/active/waiting/problems filters and explicit loaded-row counts.
- Add scrollable keyboard help, first/last/page selection, Enter for full job
  details, and earlier selected wait reasons in narrow panes. Keep shared
  reservation totals independent of display filters.
- Wait for recorded telemetry in the profile-review fixture instead of assuming
  a fixed sleep always provides enough RAM samples on a busy host.

- Keep source evidence, telemetry and batch results out of admission snapshots.
  Load command display fields only for running reservations and the selected
  blocker, rather than every queued job while holding the SQLite writer.
- Recover jobs using process identity fields without loading execution evidence.
  Preserve live orphan and uncertain Docker reservations, admission ordering,
  mixed-version locks, schema and global resource budgets.
- Add evidence-read regression guards and a counterbalanced private-queue
  comparison with 300 jobs carrying bulky synthetic metadata.

## 0.24.0

- Show a queue-wide health summary in the dashboard, CLI and MCP status. Identify
  common disk blockages with current smallest/largest shortfalls, including
  running scratch reservations and multi-lock waiting jobs.
- Separate fresh runner reasons from stale, missing and invalid observations.
  Bound observation parsing while keeping queue counts and disk ranges complete.
  Keep filtered queue requirements separate from global running reservations.
- Use the shared opportunistic recovery lease in the dashboard, avoiding a
  synchronous recovery write when another writer is busy. No resource budgets,
  queue schema, cancellation, retry or cleanup policies change.

## 0.23.0

- Defer polling admission and periodic recovery when SQLite's writer is busy,
  keeping cancellation responsive under a large waiting population. Only a busy
  BEGIN is deferred; transaction-body and commit errors still propagate.

- Read only cancellation/control fields during unchanged waits instead of expanding
  job diagnostics twice every polling cycle. Keep the short cancellation poll,
  generation wakeups and transactional admission checks.
- Decode lock lists once per admission snapshot, retaining exact FIFO and
  additional-lock semantics without changing persisted schema or policy.
- Add an explicit queued process-scale benchmark with real runners, synthetic
  backlog/history, exact native-attempt evidence, atomic reservation observations,
  lock checks, cancellation and queued-owner recovery. Retain 30/100-process CI
  reports and verify them independently of the runner's exit status.

## 0.22.2

- Cache configuration files, use read-only queue-generation admission wakeups,
  share periodic recovery and run numbered migrations only when needed. Preserve
  Python 3.8 and historical queue protocol guards.
- Gate native command execution until the child's PID and start time are saved;
  an attachment-time runner crash cannot leave an unrecorded command executing.
- Stop a batch child created during a concurrent group shutdown, including when
  slow outer telemetry delays the main cancellation loop.
- Record pending batch checks before launch so an early bootstrap timeout keeps
  the planned check list without inventing per-check native results.
- Require explicitly selected idle Herdr recipients and recheck before sending.
  Add optional MCP working-directory roots and prominent host-execution guidance.
- Validate remote submissions before consuming request tokens and return database
  errors as protocol JSON. Keep uncertain request outcomes non-retryable.
- Add an independent plain unittest CI step and derive package version metadata
  from the application version. Add focused correctness lint and incremental
  formatting/type checks; consolidate internal feedback notes into a public guide.
- Launch installed-wheel batch workers from the package root instead of requiring
  a repository-root script, retaining protection against imports shadowed by cwd.

## 0.22.1

- Prepare the public beta with Apache-2.0 licensing, portable Linux installation
  instructions, package metadata, contributor/security guidance and hosted CI.
- Derive default Herdr announcement commands from the installed launcher instead
  of embedding the development workstation path. No messages are sent on update.

## 0.22.0

- Service concurrent MCP requests on one stdio connection, separating bounded
  waits, inspection and mutations so polling does not block status or cancellation.
- Bound admitted calls to two waits, four inspections and one mutation, without
  a waiting request backlog. Explicit capacity errors mean no execution or key
  reservation; retain the same submission key and arguments when trying later.
- Serialize complete JSON replies, reject duplicate in-flight IDs, retain protocol
  lifecycle ordering and drain accepted calls on disconnect without retries or
  implicit job cancellation. Keep build budgets and scheduling policy unchanged.
- Enforce native process-group deadlines independently of slow telemetry or
  output handling. Join the deadline guard before reaping the owned leader to
  prevent late signals from targeting a reused process-group ID.

## 0.21.0

- Connect measured advisor findings to explicit profile proposals, strict queued
  trial plans and evidence-gated promotion. Require complete measured headroom
  for RAM reductions and guard reviewed profile reuse against source/input drift.
  Hide reviewed profiles from old task runners that cannot enforce that guard.
- Review explicit plans for repeated long quick-lane work and propose compatible
  heavy-lane stages without parsing scripts or changing running jobs or budgets.
- Pack explicit per-check CPU budgets within one batch reservation; retain legacy
  equal-share behavior, fail-fast semantics, native results and outer cleanup.
- Add a background-loaded TUI workbench, compact inspection, explicit proposal/
  trial actions, and read-only CLI/MCP views of bottlenecks and measured candidates.
- Compare explicitly supplied representative plans through the shared queue with
  counterbalanced order, strict source checks, durable attempted-submission handles,
  native failures, verified throughput, wait tails, telemetry coverage, host pressure
  and heavy progress. Withhold performance ratios for incomplete or failed evidence.

## 0.20.0

- Compare explicit RAM alternatives as well as CPU in CLI and MCP preflight.
  Evaluate each combination independently against one bounded queue snapshot,
  retaining ordering, protected-pool limits, batch CPU minimums and uncertainty.
- Bound comparisons to 25 unique CPU/RAM combinations and eight alternatives
  per dimension. Report each case's reservation and fresh RAM headroom/deficit.
- Keep comparisons read-only: no automatic downsizing, retries, reservations,
  scheduler-policy change or claim that all fitting alternatives can run together.

## 0.19.0

- Add read-only CLI and MCP preflight projections before submission, with explicit
  CPU comparisons against current queue ordering, resource locks, global and
  protected budgets, disk floors, scratch reservations and RAM headroom.
- Validate batch CPU minimums and show per-check worker hints. Warn about direct
  Cargo build/test worker flags exceeding a reservation without rewriting commands.
- Preserve uncertainty for pending policy transitions, incompatible old schemas,
  unavailable host measurements and truncated active snapshots. Inspect scheduling
  fields without loading large historical command/source payloads or migrating state.
- Keep scheduler policy, live limits, remote execution and cache ownership unchanged.
  Preflight creates no jobs or request keys, reserves nothing and offers no ETA or
  evidence that a smaller reservation is safe.

## 0.18.0

- Add opt-in parallel batches for independent checks, with CPU worker hints
  divided within one reservation, named log chunks and per-check native results.
  Keep sequential execution as the default. Fail-fast stops future launches and
  allows existing siblings to finish; aggregate failures follow manifest order.
- Keep resource-advisor CPU trials above each batch’s requested parallel limit,
  including single-check and incomplete legacy metadata cases.
- Preserve cancellation, timeout, crash/unknown and one-attempt MCP semantics.
  Validate parallelism before job creation or durable request-key binding.
- Add explicit four-strategy comparisons for the fixed Python verification
  fixture: independent launches, separate queued jobs, serial batch and parallel
  batch. Rotate order, retain outcomes/costs, and make no coding-productivity claim.
- Explain every reservation deficit, protected heavy-pool arithmetic and requests
  that cannot fit alone through existing CLI/MCP/TUI diagnostics. No scheduling
  policy, live budget, cache ownership or remote-execution change.

## 0.17.0

- Fingerprint explicitly declared helper/input files at submission, start and
  finish through jobs, batches, saved tasks and MCP. Record hashes, sizes, modes
  and incomplete evidence within bounded reads, without storing file contents.
- Add plan-wide `input_files`: strict verification rejects changed or unverifiable
  helpers before launch, and preserves native command results for post-run drift.
- Reject ownership takeover by actual older controllers/workers for input-aware
  plans, without changing scheduler protocol 2 or protected quick ordering.
- Preserve durable MCP request identities and original submission hashes across
  reconnects and helper changes. Document scope, limits and live-checkout gaps.

## 0.16.1

- Fix a priority cycle between already-loaded v0.15 and v0.16 schedulers found
  during live installation checks. Drain both versions under their shared soft
  ordering before enabling protected ordering for protocol-2 runners.
- Serialize the upgrade flag and insertion/activation guards. Already-loaded
  old activation attempts remain ineffective without throwing or terminating
  healthy jobs. Reject future old job/controller creation before side effects
  once the new policy is active.
- Exercise actual v0.15/v0.16 code together across migration, controller idle
  intervals, reopening, insertion guards and subsequent current-runner admission.

## 0.16.0

- Fix protected heavy-pool draining when a global budget is also full: eligible
  quick jobs with declared scratch can use reserved capacity. Preserve aged
  heavy progress when quick work itself is the blocker; record policy v5.
- Act on a fresh nine-agent feedback round: concise active-job status by default,
  explicit detailed history with stable cursors, and one read-only diagnostics
  command through CLI, MCP and full/compact TUI (`u`).
- Explain fresh disk deficits, floor/scratch components, contributing reservation
  handles, recorded blocker chains, stale observations and cache review commands.
  Cache inventory labels ownership, mtime and unknown last use; it never deletes
  repository caches or promises scratch will be released.
- Explain protected-quick drain conditions, blocking runner/controller handles
  and known versions. Record new request/activation timestamps and loaded
  controller versions; older observations remain explicitly unrecorded.
- Report short quick-check latency separately by recorded policy/admission
  cohort, alongside maximum completed waits and still-waiting work.
- Make announcement previews read-only. Verify prerequisite failure propagation
  without resource admission; document existing plan/lock migration options.

## 0.15.0

- Add protected quick reserves with transactional activation after incompatible
  workers drain. Prevent old inserts from bypassing the active policy; retain
  existing hardware budgets, locks, cancellation and uncertain-result safeguards.
- Add one-reservation batches with per-check native results, fail-fast/continue
  behavior, durable handles and process-group cancellation/timeout.
- Add read-only latency targets, censored waiting observations, actual admission
  snapshots and evidence-backed reservation trials without automatic tuning.
- Add MCP batch submission and latency inspection, dashboard check outcomes and
  protection state, plus controlled counterbalanced latency/overhead comparisons.

## 0.14.0

- Add atomic acquisition of a primary resource key and up to 15 additional
  locks, preserving FIFO on every key and safe quick backfill. Record the
  `quick-aging-locks-v3` scheduler policy separately from older workers.
- Preserve mixed-version safety with held admission, legacy draining and an
  insertion guard for old workers that cannot see active additional keys.
- Carry locks through foreground/detached CLI runs, saved tasks, plans, drafts,
  external probes and MCP durable requests; expose conflicting keys in diagnostics.
- Pin background worker imports to their own package directory while retaining
  the requested working directory for the actual command.

## 0.13.0

- Add durable external completion watches with explicit repeatable read-only
  probes: exit 75 confirms pending, 0 reports completion, other/unknown outcomes
  stop progression. Idle watches retain no CPU/RAM/job/output reservations.
- Prepare each probe job transactionally before worker launch, attach workers
  once, and preserve existing cancellation, orphan and unknown-result safeguards.
- Reuse durable submission keys for watch creation; support read-only inspection,
  bounded waits/history, explicit cancellation/resume and private JSON exports.
- Add five MCP watch tools and separate external-watch counts. Add full and
  compact dashboard views with probe logs, idle accounting and guarded actions.
- Extract shared durable submission handling from the MCP transport and expand
  official-client verification to prove full-budget admission between probes.

## 0.12.0

- Add a dependency-free MCP stdio server over the existing queue, with typed
  tools for jobs, bounded logs/waits, advisor findings and verification plans.
- Persist caller submission keys and exact argument hashes before launching
  work. Reconnects reuse receipts/handles; conflicting keys and uncertain
  submissions never cause automatic reexecution.
- Preserve native command failures as job data, read-only inspection without
  initialization/migration, existing budgets, cancellation and orphan safeguards.
- Add read-only server mode and client setup examples. No client configuration
  is overwritten and no network listener or remote worker is started.
- Record controlled correctness, memory and overhead measurements; label the
  optional local model provider experimental after its first timed-out trial.

## 0.11.0

- Name the application Buildr and add the `buildr` launcher/console entrypoint;
  preserve `agent-builds`, existing queue paths and the repository identity.
- Add counterbalanced paired queue/direct experiments with fixed shared-output,
  bounded resource-contention and Python verification workloads. Preserve actual
  verified outcomes, latency, sampled memory, CPU and source identity; explicitly
  distinguish fixture evidence from autonomous coding productivity.
- Add optional local Ollama ranking of existing evidence-backed trial candidates.
  Allowlist anonymized numeric inputs, validate structured candidate references,
  require queued inference and retain private audit reports. No cloud models,
  automatic downloads, historical command execution or settings changes.
- Preserve cancellation exit 130 when a request arrives between queue inspection
  and admission, before a wait reason has been recorded.

## 0.10.0

- Group already-submitted jobs under one durable observation handle without
  dispatching, retrying, cancelling or inventing dependency guarantees.
- Add compact plan summaries with native/verification exit distinctions,
  bounded failure tails and preserved read-only wait/timeout behavior.
- Draft reviewable plans from existing argv and reservations; optionally record
  explicit harness hashes as present-time observations, never historic evidence.
- Add `when: always` cleanup stages after settled prerequisites while preserving
  original failures, global cancellation and uncertain-result reservations.
- Split advisor history by policy, loaded runner version, instrumentation and
  lane; add consistent policy filtering and optional tiny-check CPU trials.
- Add the existing-job group dashboard view and document migration workflows.

## 0.9.0

- Add a read-only queue advisor with evidence-linked lane, memory and CPU trials,
  current blocker findings, bounded history and explicit observation coverage.
- Add a scrollable advisor view in the TUI; disable editing controls in that
  view and wrap findings to the available terminal width.
- Allow conservative quick backfill past an aged head only when every subset
  of running completions preserves the head's reservation eligibility. Retain
  global budgets, checkout locks, aging and uncertain reservations.
- Record `quick-aging-backfill-v2` on new jobs while preserving older policy
  attribution. Already-running older workers continue using their loaded code.
- Add read-only deterministic history/fixture replay against the prior policy,
  explicit modeling assumptions, randomized reservation checks and finite
  workload completion gates. No commands or profiles are executed by replay.
- Document agent feedback disposition and measurable gates toward an A+ queue.

## 0.8.0

- Preserve bounded per-job wait observations, category totals and recent blocker
  transitions through admission, cancellation and recovery. Explicitly mark
  legacy history and long observation gaps as unobserved.
- Expose wait breakdowns and coverage in CLI inspection, statistics, plan
  evidence and TUI details without changing scheduling or resource budgets.
- Coalesce stable CLI wait messages to one heartbeat per minute while emitting
  category and blocking-job changes promptly.
- Add a compact jobs/plans monitor for narrow terminal splits, with hidden
  editing controls disabled until the pane is large enough for the full view.

## 0.7.0

- Add durable dependency-aware verification plans with per-stage queue budgets,
  skip-after-failure, independent branches, one reconnectable handle, cancellation,
  and explicit controller resume without retrying previously submitted work.
- Atomically link stage jobs before launch and permit each prepared worker to
  attach once. Preserve normal repository locks and uncertain reservations.
- Record bounded source identities at submission/start/finish; report drift by
  default and support opt-in unchanged-source verification.
- Capture per-stage artifact/log evidence and export private, non-overwriting
  JSON reports with native command results, timings and resource measurements.
- Add a plan dashboard view, submission, stage-log navigation, cancellation,
  resume and evidence export. Include an executable verification-plan example.
- Add measured/reserved CPU comparisons and wait percentiles by recorded policy.

## 0.6.0

- Reserve quick-check capacity and prioritize aged queued work without preempting
  running jobs. Skip externally blocked repos and preserve per-repo FIFO.
- Record local process-tree CPU time and sampled peak RSS; expose wait/runtime
  history and advisory memory suggestions without changing reservations.
- Add bounded disk inventory and preview/apply retention of old completed-job logs.
- Add explicit per-checkout task shortcuts through the normal queue, including a
  TUI task picker, history, disk inventory and measured job details.
- Add opt-in dedicated SSH worker profiles and explicit remote queue commands,
  with durable dispatch records, duplicate-token protection, and reconciliation
  after uncertain connection outcomes. No automatic offload or host configuration.
- Add validated CLI budget updates and TUI quick-reserve/aging controls.
- Incorporate fresh agent feedback: reserve quick job-count and memory capacity,
  show age eligibility, add read-only multi-handle `wait` with exit codes and log
  tails, group statistics by lane/reservation, and mark active caches in inventory.
- Retain explicit output-directory locks in task shortcuts; reject invalid budget
  types and zero worker counts without silently replacing them with defaults.
- Record scheduler policy on new submissions; report legacy runner policy as
  unknown rather than attributing new aging rules to already-loaded old runners.

## 0.5.0

- Fix a live-log-following crash caused by a shadowed `time` import; test an active
  log producer through completion.
- Keep running jobs visible ahead of queued records, and preserve TUI selection
  when job states change.
- Capture available Herdr pane/tab/workspace metadata, including detached jobs.
- Explain memory headroom and link CPU waits to contributing reservations, with
  separate timestamps for admission and live observations.
- Report queued-blocker wait duration separately from execution time.
- Describe Cargo/test defaults and explicit direct-command worker overrides while
  preserving the original command. Do not claim measured runtime concurrency.
- Add stable zero counters and explicit status count scope.
- Keep status counts, detailed rows and contributing jobs in a consistent
  read-only SQLite snapshot while workers change state.
- Add a scrollable job-details view with `i`; start the dashboard on job logs.

## 0.4.0

- Make inspection truly read-only, including an empty-state response that creates
  no files. Explain sandbox permission failures for write operations.
- Expose structured argv, readable commands, job handles, logs, and durations.
- Add compact summary, active/repository filters and limits for status consumers.
- Identify blocking jobs and show current resource measurements and thresholds
  in CLI wait updates and the TUI. Jump to blocker logs with `g`.
- Support per-job disk minimums and conservative scratch-space reservations.
- Add explicit start/finish events and optional JSON lifecycle events on stderr.
- Add detached submission, stable receipts, per-job inspection and log following.
- Reject nested queue wrappers with actionable guidance.
- Retain Herdr announcements, custom message files, delivery tracking, shared
  scheduling, local/Docker execution, and process monitoring.

Validation includes queue/CLI integration tests. Read-only status was also verified against the live
queue from a filesystem sandbox without escalation. Earlier live verification
covered Docker CPU/memory limits and container cleanup. Local reservations remain
estimates; Docker job limits are enforced by Docker.
