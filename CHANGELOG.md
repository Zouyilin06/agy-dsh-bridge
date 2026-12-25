# Changelog

All notable changes to `agy-dsh-bridge` are documented in this file.

The format is based on Keep a Changelog, and this project adheres to Semantic Versioning.

## [2.3.0] - 2026-12-25

### Added

- `agy-dsh-audit` / `python -m agy_dsh_bridge.token_audit`: read-only raw-ledger token health report for Antigravity and DSH, with per-agent prompt statistics, session concentration, reread factor, and context-budget warnings. An optional external `zstd` executable decompresses DSH session logs.
- Planner context-budget, compact-handoff, model-switch, and scoped-delegation guidance in `skills/dsh/SKILL.md` and `rules/AGENTS.md`, plus README and contributor-layout documentation.

### Fixed

- `LiveTracker._record_usage` now recovers the cache-read residual from `totalTokens` when a retried `step_end` event omits `cacheReadTokens`. This corrects live cache-hit/read totals while leaving explicit cache values and all other usage paths unchanged.
- `scan_http_mcps` now honors the resolved preset `include`/`exclude` filters, matching the skill scan; current `minimal`/`coding` presets still retain the Gemini docs MCP because `gemini-api` remains included.

## [2.2.0] - 2026-12-25

### Added

- Asynchronous swarm tools: `dsh_swarm_start` launches a swarm in the background and returns immediately with a `swarm_id`; `dsh_wait` waits up to `max_wait_seconds` (default 120, capped at 150) and returns either the finished swarm report or live reconciled status; `dsh_cancel` terminates a worker, swarm, or background job process tree. Running swarms remain visible through `dsh_status`.
- Concurrent MCP stdio request loop: JSON-RPC requests are dispatched to a thread pool with serialized stdout writes, so long-running `dsh_run`/`dsh_swarm` calls no longer block `ping`, `dsh_wait`, `dsh_cancel`, or status requests.
- Automatic git worktree isolation for swarms: `isolate_worktrees` (default `false`) and `base_ref` (default `HEAD`) give each writable worker its own worktree and `dsh/<swarm_id>/<n>-<label>` branch under `<logs>/worktrees/<swarm_id>/`, record branch, diff stat, and worktree path in worker results, roll back worktrees if creation fails, and suppress shared-`cwd` warnings when isolation is active. New `dsh_worktree_cleanup` tool removes a swarm's worktrees, prunes metadata, and optionally deletes its branches (`delete_branches`).
- Per-worker model/provider routing: `model` and `provider` can be set per task and/or at the run or swarm level. Temporary Cordis `--patch` overlays override `agent-default-model` while preserving the configured provider when `provider` is omitted; overlays are cleaned up after each run.
- `retry_on_idle` auto-resume for `dsh_run`, `dsh_resume`, and swarm tasks (default 0, capped at 2): after an idle timeout, the worker resumes its existing session with a continuation prompt.
- Lean skill presets for `sync.py`: `--preset minimal|coding|science|full` (default `full`) and `--list-presets`. Presets trade startup token cost against plugin breadth, and explicit `--include`/`--exclude` flags override or extend them.
- Zero-dependency HTTP/SSE browser dashboard via `watch.py --web` (also reachable through the `bin/watch-dsh` wrappers), with `--host`, `--port`, `--no-open`, `/api/status`, an `/events` SSE stream, and a per-worker log tail endpoint. Standalone `web_watch.py` entry point supports `--logs-dir`, `--host`, `--port`, and `--no-browser`.
- `watch.py --worker <ID_OR_LABEL>` prints the last 60 lines of the newest matching worker log and exits, preferring exact worker IDs and falling back to fuzzy filename or label matches.

### Changed

- Updated the package metadata and plugin manifest to version 2.2.0.
- Swarm reports now include per-worker `branch`, `diff_stat`, and `worktree_path` metadata when isolation is enabled, and status snapshots include `changed_files` and `has_changes`.

## [2.1.0] - 2026-12-25

### Added

- Native Antigravity plugin bundle installation through `installer.py --target plugin`, plus global MCP registration through `--target global-mcp`, with `--dry-run`, `--python`, `--sync-skills`, `--bootstrap-headless`, and a readiness summary.
- Cross-platform skill and MCP sync through `sync.py`: validates Antigravity `SKILL.md` frontmatter, maintains a managed Cordis patch block for `desktop`, `headless`, or `all` profiles, supports OAuth-free public HTTP MCP mounting with on-demand tool loading (`--with-public-mcp`), depth-0 skill mirroring (`--copy-depth0`), backups, and managed-block removal (`--remove`).
- Headless profile bootstrapping (`--bootstrap-headless`): restores saved credential entries and mirrors desktop LLM configuration blocks into the headless `cordis.patch.yml` with backups.
- Process-tree timeout and optional idle timeout guards that terminate workers and their children using `taskkill /F /T` on Windows and process-group `SIGKILL` on POSIX; per-worker `idle_timeout_seconds` is supported for single, resume, and swarm calls.
- PID liveness reconciliation that flags stale active records as `INTERRUPTED` when the bridge PID is gone, and highlights live workers idle for 45s or more as `STALLED!`.
- Live dashboard enhancements: `--once`, `--interval`, `--logs-dir`, `--no-clear`, cache-hit bar, per-worker token/cache/tok-s columns, and effective swarm output throughput.
- `unittest` test suite and GitHub Actions CI matrix covering Ubuntu, Windows, and macOS on Python 3.10, 3.12, and 3.13.
- Repository documentation: `README.md`, `CONTRIBUTING.md`, and `CHANGELOG.md`.

### Changed

- Made discovery, path handling, logging, installation, and sync platform-neutral through `DSH_CMD`, `DSH_HOME`, `DSH_PROFILE`, and `DSH_BRIDGE_LOGS_DIR`; the runtime remains standard-library-only on Python 3.10+.
- Updated the plugin manifest and package metadata to version 2.1.0.
- The watch dashboard now reconciles liveness and tolerates partial, stale, or malformed status fields without crashing.

### Fixed

- Stale `running` records left by a crashed or killed bridge process now display as `INTERRUPTED` instead of appearing active.
- Timed-out and idle-timed-out workers now clean up their child process trees instead of leaving orphaned processes behind.
- Legacy and partial status documents no longer break dashboard rendering.

## [2.0.0] - 2026-12-18

### Added

- Agentic execution mode (`mode="agentic"`): prepends autonomous plan -> implement -> verify -> fix instructions and defaults `approval_policy` to `never`.
- Parallel swarm execution through `dsh_swarm`: runs up to 8 DeepSeek Harness workers concurrently (default `max_parallel` is 4), each with its own worker identity, live log, and session; returns aggregate usage, per-worker summaries, and session IDs.
- Per-task swarm options: `label`, `prompt`, `cwd`, `permission_mode`, `add_dirs`, and `idle_timeout_seconds`, plus warnings when multiple writable workers share a `cwd`.
- Session continuation through `dsh_resume` and live status reporting through `dsh_status`.

### Changed

- Swarms default to agentic mode and non-interactive `approval_policy="never"` unless overridden.
- Worker timeouts default to 600 seconds and are capped at 1800 seconds; default parallelism is 4 with a hard cap of 8.

## [1.1.0] - 2026-12-10

### Added

- Streaming `LiveTracker` for DeepSeek Harness `--json` events: sessions, turns, steps, tool calls/results, errors, final text, token usage, cache reads/writes, cache-hit percentage, and output tokens per second.
- Per-worker logs and atomic JSON status files under `<DSH_HOME>/bridge-logs/workers`, swarm snapshots under `swarms`, and pruning of old worker records.
- MCP progress notifications when the client supplies a progress token.
- `dsh_status` for reporting latest run, active workers, and latest swarm data.
- `watch-dsh` live terminal monitor (Windows `.cmd` and POSIX `.sh`) with multi-worker table, cache bar, single-run details, and `--once` / `--interval` options.

### Changed

- Worker summaries now include session ID, elapsed time, step and tool counts, token/cache/speed usage lines, and live log paths.

## [1.0.0] - 2026-12-01

### Added

- Initial zero-dependency MCP stdio bridge (`mcp_server.py`) using JSON-RPC 2.0 and supporting protocol versions `2025-03-26` and `2024-11-05`.
- `dsh_run` tool for delegating a prompt to DeepSeek Harness in the headless profile and returning the answer and session ID.
- `dsh_health` readiness check for the DeepSeek Harness executable, profile patch, logs directory, and Python runtime.
- Cross-platform DeepSeek Harness discovery with environment overrides for custom installations, home directories, and profiles.
