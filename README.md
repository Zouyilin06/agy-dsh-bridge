# agy-dsh-bridge

**Google Antigravity <-> DeepSeek Harness Bridge Plugin**

Keep Google Antigravity (Gemini) as the head planner and reviewer while offloading heavy multi-step coding, test, and repair loops to DeepSeek Harness. This saves Google/Gemini quota for high-leverage planning and review, and allows independent tasks to run across up to 8 parallel DeepSeek Harness workers through a local, zero-dependency MCP bridge.

## Architecture

```mermaid
flowchart LR
    subgraph AG["Google Antigravity"]
        PLAN["Gemini head planner / reviewer<br/>/dsh, /dsh agentic, /dsh swarm"]
        CLIENT["Antigravity MCP client"]
        PLAN --> CLIENT
    end

    subgraph BRIDGE["agy-dsh-bridge (local, Python stdlib)"]
        MCP["mcp_server.py<br/>MCP stdio server + thread pool + tool routing"]
        JOBS["jobs.py<br/>JobRegistry + async wait/cancel"]
        ROUTE["worktrees.py + overlays.py<br/>git worktree isolation + model/provider patches"]
        TRACK["telemetry.py<br/>LiveTracker + usage stats + liveness"]
        DISC["discovery.py<br/>DSH resolution + process-tree kill"]
        WATCH["watch.py + web_watch.py<br/>terminal + HTTP/SSE browser dashboard"]
        SYNC["sync.py / installer.py / presets.py<br/>skill/MCP sync + presets + bootstrap"]
        LOGS[("~/.dsh/bridge-logs<br/>worker/swarm logs + status JSON")]
    end

    subgraph DSH["DeepSeek Harness"]
        PROFILE["Cordis profiles<br/>desktop + headless"]
        STANDARD["standard worker<br/>--profile headless"]
        AGENTIC["agentic worker<br/>plan -> edit -> verify -> fix"]
        SWARM["swarm pool<br/>up to 8 parallel workers"]
    end

    CLIENT -->|"JSON-RPC over stdio"| MCP
    MCP --> DISC
    MCP --> TRACK
    MCP --> JOBS
    MCP --> ROUTE
    MCP --> STANDARD
    MCP --> AGENTIC
    MCP --> SWARM
    ROUTE --> SWARM
    STANDARD --> TRACK
    AGENTIC --> TRACK
    SWARM --> TRACK
    TRACK --> LOGS
    TRACK -.->|"progress notifications"| MCP
    SYNC -.->|"managed profile patch"| PROFILE
    LOGS --> WATCH
```

## Key Features

- **Zero-dependency Python 3.10+ stdlib:** The MCP stdio server, discovery helpers, telemetry tracker, installer, sync tool, token-health audit, and dashboard use only the Python standard library.
- **Concurrent MCP stdio loop:** JSON-RPC requests run on a thread pool with serialized stdout writes, so long workers and background swarms never block `ping`, status, wait, or cancel requests.
- **`/dsh` standard, agentic, and swarm modes:** Run one direct worker, one autonomous plan/implement/verify/fix worker, or a parallel swarm of up to 8 workers (default concurrency: 4).
- **Async swarms and cancellation:** Start a swarm in the background with `dsh_swarm_start`, poll with `dsh_wait`, monitor with `dsh_status`, and stop a worker, swarm, or job with `dsh_cancel` (which terminates the process tree).
- **Automatic git worktree isolation:** Set `isolate_worktrees: true` to give every writable swarm worker its own git worktree and `dsh/<swarm_id>/*` branch, then inspect branch/diff summaries and clean up with `dsh_worktree_cleanup`.
- **Per-worker model/provider routing:** Override `model` and/or `provider` per run, per swarm, or per task; the bridge writes a temporary Cordis `--patch` overlay and preserves the configured provider when `provider` is omitted.
- **Idle-timeout auto-resume:** `retry_on_idle` (0-2) automatically resumes the same session after an idle timeout instead of failing the task outright.
- **Windows/POSIX process-tree timeout and idle timeout guard:** Enforces total and optional idle timeouts, then terminates the worker process tree with `taskkill /F /T` on Windows or process-group `SIGKILL` on POSIX.
- **PID liveness reconciliation (`STALLED!` / `INTERRUPTED`):** Reconciles status files against live bridge PIDs so stale records show `INTERRUPTED`; live workers with no events for 45s are highlighted as `STALLED!`.
- **Live multi-worker monitors:** `watch-dsh` renders an ASCII dashboard and `watch.py --web` serves a zero-dependency local HTTP/SSE browser dashboard with per-worker log tails; `watch.py --worker <ID_OR_LABEL>` prints the tail of one worker log.
- **Raw-ledger token health audit:** `agy-dsh-audit` (or `python -m agy_dsh_bridge.token_audit`) reports per-agent tokens, prompt per call, cache hit, session concentration, reread factor, and soft context-budget warnings from local raw usage metadata. It is especially useful when a ccusage run reports skipped Antigravity inputs.
- **Cross-platform skill/MCP sync, lean presets, and headless bootstrap:** `sync.py` validates and syncs Antigravity skills into a managed Cordis profile block, supports `--preset minimal|coding|science|full` to cut startup tokens, can mount OAuth-free public HTTP MCP servers on demand, and can bootstrap the DeepSeek Harness headless profile.
- **Session continuity and health checks:** MCP tools for resuming a session (`dsh_resume`), inspecting reconciled status (`dsh_status`), and checking DeepSeek Harness readiness (`dsh_health`).

## Quick Start

### Prerequisites

- Python 3.10 or newer available as `python3`, `python`, or `py -3`.
- DeepSeek Harness installed and runnable. The bridge auto-discovers common desktop installations and `dsh` on `PATH`; set `DSH_CMD` to override.
- Google Antigravity (or another MCP client) configured to launch the bridge.

Run the commands below from the repository root. Use `python3` on macOS/Linux or `py -3` on Windows if `python` is not your Python 3.10+ interpreter.

### (A) Native plugin install via `installer.py`

Preview the install, then install the native Antigravity plugin bundle:

```bash
python src/agy_dsh_bridge/installer.py --target plugin --dry-run
python src/agy_dsh_bridge/installer.py --target plugin
```

The installer copies the plugin bundle into `~/.gemini/config/plugins/agy-dsh-bridge` by default, updates the interpreter in `mcp_config.json` when needed, and prints a readiness summary. Useful options:

- `--sync-skills --bootstrap-headless` runs skill sync and headless bootstrapping right after install.
- `--target global-mcp` merges the bridge into the global Antigravity `mcp_config.json` (with a `.bak` backup) instead of installing a plugin bundle.
- `--python <PATH>` selects an explicit Python interpreter; `--plugins-dir <DIR>` and `--config-dir <DIR>` override default locations.

Restart Antigravity after installing so it reloads plugins and MCP configuration.

### (B) Manual global `mcp_config.json`

Merge the server entry into `~/.gemini/config/mcp_config.json` (or your Antigravity global MCP config):

```json
{
  "mcpServers": {
    "agy-dsh-bridge": {
      "command": "python3",
      "args": [
        "<ABSOLUTE_REPO_PATH>/src/agy_dsh_bridge/mcp_server.py"
      ]
    }
  }
}
```

Replace `<ABSOLUTE_REPO_PATH>` with the absolute path to this repository. On Windows, use `"command": "python"` (or `"command": "py"` with `"-3"` as the first item in `args`). Use forward slashes or escaped backslashes in JSON paths. Restart Antigravity after editing.

### (C) Sync Antigravity skills and bootstrap the headless profile

Preview first, then apply:

```bash
python src/agy_dsh_bridge/sync.py --bootstrap-headless --profile all --dry-run
python src/agy_dsh_bridge/sync.py --bootstrap-headless --profile all
```

`sync.py` scans Antigravity plugin skill roots (`~/.gemini/config/plugins/*/skills` by default) and idempotently maintains a managed block in `~/.dsh/profiles/<profile>/cordis.patch.yml`. With `--bootstrap-headless`, it also enables saved credential-restore entries and mirrors the desktop `llm-pi-ai` and `agent-default-model` blocks into the headless profile when missing. Existing files are backed up as `*.bak`.

Optional flags:

- `--preset minimal|coding|science|full` selects a skill preset (default: `full`); `--list-presets` prints the table below and exits.
- `--with-public-mcp` mounts OAuth-free HTTP MCP servers declared by Antigravity plugins with on-demand tool loading; OAuth-gated servers are skipped.
- `--copy-depth0` mirrors root-level `SKILL.md` folders into `<DSH_HOME>/skills/<name>/`.
- `--include` / `--exclude` filter plugin folder names; `--plugins-dir` / `--dsh-home` override default locations.
- `--remove --profile all` removes the managed sync block.

### Skill presets

Presets reduce startup token cost by excluding plugins you do not need. Preview the resolved filters with `sync.py --preset <name> --dry-run`, or list them with `python src/agy_dsh_bridge/presets.py`.

| Preset | Includes | Excludes | Best for |
| --- | --- | --- | --- |
| `full` | All discovered plugins | None | Full breadth (default) |
| `minimal` | All except heavy domain packs | `animation-skills`, `chemistry`, `genomics`, `scientific-literature`, `structural-biology`, `science-overview`, `mumo`, `android-cli-plugin` | Lean coding with the lowest startup token cost |
| `coding` | All except media/science packs | `animation-skills`, `chemistry`, `genomics`, `scientific-literature`, `structural-biology`, `science-overview` | Software development, infra, browser, and docs work |
| `science` | `chemistry`, `genomics`, `scientific-literature`, `structural-biology`, `science-overview`, `gemini-api` | None | Scientific research workflows |

An explicit `--include` list replaces the preset's include list, while `--exclude` entries are merged with the preset's exclusions. `--preset` applies to plugin scanning for skill sync and `--with-public-mcp`.

Review the generated patch and `.bak` files before committing or sharing them.

## Usage

Antigravity prompt workflows map to the bridge's MCP tools: `dsh_run`, `dsh_swarm`, `dsh_swarm_start`, `dsh_wait`, `dsh_cancel`, `dsh_worktree_cleanup`, `dsh_resume`, `dsh_status`, and `dsh_health`.

| Workflow | Behavior | Parallelism |
| --- | --- | --- |
| `/dsh <task>` | Standard single worker; executes the prompt directly with the headless profile. | 1 worker |
| `/dsh agentic <task>` | Adds autonomous plan/implement/verify/fix instructions and defaults `approval_policy` to `never`. | 1 worker |
| `/dsh swarm <tasks>` | Splits independent tasks across concurrent workers (agentic mode by default), each with its own session, log, and usage stats. | Up to 8 workers; default `max_parallel` is 4 |
| `dsh_swarm_start` + `dsh_wait` | Starts a swarm in the background, then polls or cancels it without blocking the MCP connection. | Up to 8 workers; default `max_parallel` is 4 |

Examples:

```text
/dsh audit this repository in read-only mode and list top refactoring priorities

/dsh agentic implement the requested feature, add unit tests, and fix failures until green

/dsh swarm split this multi-module refactor across parallel DeepSeek Harness workers
```

A more explicit swarm prompt:

```text
/dsh swarm run these independent tasks with disjoint file ownership:
1. api: implement the new endpoint and its unit tests
2. ui: update the settings panel and its tests
3. docs: update usage docs and changelog
Run each task's relevant tests before finishing. Use read-only mode for audits.
```

Timeouts and permissions:

- `timeout_seconds` defaults to 600 and is capped at 1800 per worker.
- `idle_timeout_seconds` defaults to 0 (disabled); set a positive value to terminate workers that produce no output for that many seconds.
- Swarm tasks accept `label`, `prompt`, optional `cwd`, `permission_mode`, `add_dirs`, `idle_timeout_seconds`, `model`, `provider`, and `retry_on_idle`.
- Agentic and swarm runs default to `approval_policy: "never"`. Use `permission_mode: "read-only"` for audits and constrain writable workers to disjoint files or separate worktrees.

### Async swarm workflow

Use the asynchronous tools when you want to keep working while a swarm runs, poll periodically, or cancel it mid-flight:

1. Call `dsh_swarm_start` with the same payload as `dsh_swarm` (`tasks`, `cwd`, `mode`, `max_parallel`, `timeout_seconds`, `idle_timeout_seconds`, `model`, `provider`, `retry_on_idle`, `isolate_worktrees`, `base_ref`). It returns immediately with a `swarm_id`, `status: "started"`, worker count, mode, isolation flag, and logs directory.
2. Poll with `dsh_wait(job_id=swarm_id, max_wait_seconds=120)`. When the swarm finishes, the wait returns the same report format as `dsh_swarm`; otherwise it returns live reconciled JSON status for the swarm and its workers. `max_wait_seconds` defaults to 120 and is capped at 150; call again while `done` is `false`.
3. Watch progress with `dsh_status` or a live monitor (terminal `watch-dsh` or `watch.py --web`). Because requests are handled on a thread pool with a concurrent stdio loop, `dsh_wait`, `dsh_status`, and `dsh_cancel` stay responsive while workers run.
4. Cancel a single worker, a whole swarm, or a background job with `dsh_cancel(target_id=...)`. Matching processes and their children are terminated with the platform process-tree killer, and workers record the cancelled state.
5. When `isolate_worktrees` is enabled, each worker report includes its `branch`, `diff_stat`, and `worktree_path`. Review and merge or cherry-pick the branches you want, then call `dsh_worktree_cleanup(cwd=..., swarm_id=..., delete_branches=true|false)` to remove the worktrees (and optionally delete the `dsh/<swarm_id>/*` branches).

Example:

```text
dsh_swarm_start(
  cwd="/abs/path/to/repo",
  isolate_worktrees=true,
  tasks=[
    {label: "api", prompt: "Implement the endpoint and its unit tests.", model: "deepseek-chat"},
    {label: "docs", prompt: "Update usage docs and changelog.", permission_mode: "read-only"}
  ]
)
-> {"swarm_id": "swarm-142501-a1b2c3", "status": "started", "total_workers": 2, ...}

dsh_wait(job_id="swarm-142501-a1b2c3", max_wait_seconds=120)
-> final swarm report when done, or live JSON status while running

dsh_cancel(target_id="swarm-142501-a1b2c3")
```

### Per-worker model and provider routing

`model` and `provider` can be supplied on `dsh_run`, `dsh_resume`, `dsh_swarm`, and `dsh_swarm_start`, and on individual swarm tasks. A task-level value overrides the run/swarm default, which overrides the profile configuration.

- When either value is set, the bridge writes a temporary Cordis overlay under `<logs>/overlays/overlay-<uuid>.yml` and passes it to DeepSeek Harness as `--patch`.
- The overlay replaces the `agent-default-model` block. Because Cordis performs a full-config replacement, the bridge preserves the provider configured in the headless profile patch whenever `provider` is omitted.
- Overlays are deleted after the worker finishes; mixed models and providers can run side by side in one swarm.

### Idle-timeout auto-resume (`retry_on_idle`)

Set `retry_on_idle` to an integer from 0 to 2 (default 0) on `dsh_run`, `dsh_resume`, or swarm tasks (top-level or per task). When a worker hits `idle_timeout_seconds` and has a session ID, instead of failing immediately the bridge resumes that session automatically with a continuation prompt ("Continue from where you left off and finish the task."). The remaining retry budget decreases on each resume; total timeouts and cancellations are never retried.

### Automatic git worktree isolation

Set `isolate_worktrees: true` (default `false`) on `dsh_swarm` or `dsh_swarm_start` to isolate writable workers from each other:

- Requires `git` and a target `cwd` inside a git repository; `base_ref` selects the starting ref (default `HEAD`). If the `cwd` is not a git repository, isolation is skipped and workers remain in their configured `cwd`.
- Each writable worker receives its own worktree at `<logs>/worktrees/<swarm_id>/<n>-<label>` on branch `dsh/<swarm_id>/<n>-<label>`. Read-only workers stay in their configured `cwd`.
- If worktree creation fails, worktrees and branches created so far are rolled back and the swarm is not started.
- Swarm reports include `branch`, `diff_stat`, and `worktree_path` per worker, and status snapshots include `changed_files` and `has_changes`. Shared-`cwd` write warnings are suppressed when isolation is applied.
- Worktrees are kept after the swarm finishes so you can inspect, merge, or cherry-pick changes. Clean them up with `dsh_worktree_cleanup` (`delete_branches: false` by default); the tool returns `removed`, `branches_deleted`, and `errors`.

MCP tools:

| Tool | Purpose |
| --- | --- |
| `dsh_run` | Run one worker with `mode="standard"` or `mode="agentic"`; supports `session_id`, permissions, extra directories, timeouts, `model`/`provider`, and `retry_on_idle`. |
| `dsh_swarm` | Run 1-8 independent tasks concurrently and return aggregate stats plus per-worker summaries, session IDs, and worktree branch/diff details when isolated. |
| `dsh_swarm_start` | Start a swarm asynchronously in the background and return immediately with its `swarm_id` for polling, monitoring, or cancellation. |
| `dsh_wait` | Wait up to `max_wait_seconds` (default 120, max 150) for a background swarm job; returns the final report or live reconciled JSON status. |
| `dsh_cancel` | Cancel a worker, swarm, or background job by `target_id` and terminate its process tree. |
| `dsh_worktree_cleanup` | Remove all git worktrees for a swarm and optionally delete its `dsh/<swarm_id>/*` branches (`delete_branches`). |
| `dsh_resume` | Send follow-up instructions to an existing session; `cwd` must match the original session; supports `model`/`provider` and `retry_on_idle`. |
| `dsh_status` | Return reconciled status for the latest single run, active workers, and latest swarm. |
| `dsh_health` | Check DeepSeek Harness discovery, profile patch, logs directory, Python runtime details, and reported capabilities. |

### Live multi-worker dashboard

Start the monitor in a second terminal while a `/dsh` workflow is running:

```powershell
# Windows
bin\watch-dsh.cmd
```

```bash
# macOS / Linux
bash bin/watch-dsh.sh
# Equivalent direct invocation
python3 src/agy_dsh_bridge/watch.py
```

Useful flags: `--once` renders one frame and exits, `--interval 0.5` sets the refresh interval, `--no-clear` preserves scrollback, and `--logs-dir <DIR>` overrides the logs directory.

Browser dashboard (`--web`):

```powershell
# Windows
bin\watch-dsh.cmd --web
bin\watch-dsh.cmd --web --host 127.0.0.1 --port 8765 --no-open
```

```bash
# macOS / Linux
bash bin/watch-dsh.sh --web
# Equivalent direct invocations
python3 src/agy_dsh_bridge/watch.py --web
python3 src/agy_dsh_bridge/web_watch.py --logs-dir ~/.dsh/bridge-logs --port 8765 --no-browser
```

`--web` starts a zero-dependency local HTTP + SSE dashboard on `http://127.0.0.1:8765/` by default and opens a browser unless `--no-open` is passed. Use `--host` and `--port` to change the bind address. The page streams live snapshots from `/events` (falling back to `/api/status`) and can tail any worker's log through `/api/worker/<worker_id>/log`; the standalone `web_watch.py` entry point accepts `--no-browser` instead of `--no-open`. Keep the default loopback bind unless you intentionally want other hosts to reach the log data.

Tail a worker log from the terminal:

```bash
# Show the last 60 lines of the newest worker matching a worker ID or label
python3 src/agy_dsh_bridge/watch.py --worker api-handlers
bash bin/watch-dsh.sh --worker swarm-142501-a1b2c3-w1-api
```

`--worker <ID_OR_LABEL>` prints the last 60 lines of the newest matching worker log and exits (exit code 1 if no worker matches). Exact worker IDs are preferred; otherwise the newest log whose filename or worker label contains the query is used.

Illustrative swarm preview:

```text
========================================================================================
 DeepSeek Harness Live Monitor (agy-dsh-bridge)  -  Single / Agentic / Parallel Swarm
========================================================================================
 SWARM: swarm-142501-a1b2c3  |  Status: RUNNING  |  Mode: agentic  |  Elapsed: 18.4s  |  Parallel: 4/4
 Counts: run=3  start=0  done=1  fail=0  timeout=0
 Totals: in 48,210  |  out 9,840  |  cache [########----] 66.7%  |  Swarm Speed: 142.6 out tok/s
 ----------------------------------------------------------------------------------------
 WORKER               STATE           ELAP   IDLE   STEP   TOOLS   TOTAL TOK   CACHE%   TOK/S  ACTIVE
 api-handlers         RUNNING        18.4s     0s      3       7       8,420    71.0%    48.2  edit_file
 unit-tests           RUNNING        18.0s     1s      2       5       6,110    64.5%    39.7  run_tests
 docs-refresh         COMPLETED      12.7s     6s      4       9       9,880    68.2%    51.0  Completed
 security-audit       STALLED!       17.9s    47s      1       2       3,260    55.0%    22.4  Thinking...
========================================================================================
 Press Ctrl+C to exit.   Logs: ~/.dsh/bridge-logs  (workers/*.log | swarms/*.json)
```

`STALLED!` means the bridge is alive but the worker has been idle for at least 45 seconds. `INTERRUPTED` means the recorded bridge PID is no longer running, so the displayed state is stale rather than active.

### Token health and context budget

Run the raw-ledger audit when you need to explain a ccusage number or check whether context is growing out of control:

```bash
agy-dsh-audit --date 2026-01-15
PYTHONPATH=src python -m agy_dsh_bridge.token_audit --date 2026-01-15 --json
```

The report reads local token-usage metadata only (no prompt text) from the Antigravity transcripts under `~/.gemini/antigravity/brain` and DSH session logs under `~/.dsh/sessions`. Use `--antigravity-root` or `--dsh-home` to override those roots. DSH `.zstd` logs are decompressed in memory with `ZSTD_BIN`, `--zstd-bin`, or `zstd` on `PATH`; an unavailable decompressor is reported as an incomplete input rather than crashing. `--date YYYY-MM-DD` selects a local calendar day, and `--json` emits the machine-readable report.

The audit reports raw model-call totals and prompt statistics separately from Antigravity checkpoint rows, includes gross output (for Antigravity that includes hidden reasoning), and emits soft warnings for an average Antigravity prompt above 100k tokens, any Antigravity session above 10M tokens, a reread factor above 15x, or more than 10% of Antigravity model calls with cache hit below 80%. Missing/unreadable inputs or malformed rows set `complete=false`; scripts using `--json` should check that field as well as the warnings. A `skipped N inputs` warning from ccusage means its total is incomplete; do not compare it with an earlier screenshot as if tokens had disappeared.

Keep the planner's context small: prefer a fresh Antigravity thread for each task or major phase, write a compact handoff (goal, decisions, files, next step, verification) around 60k-80k prompt tokens, avoid switching model families inside a long thread, and send bulky reads/tests to scoped DSH workers rather than pasting logs into the planner. See `skills/dsh/SKILL.md` and `rules/AGENTS.md` for the workflow guardrails.

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `DSH_CMD` | Auto-discovered | Explicit DeepSeek Harness executable or wrapper. A value ending in `.py` is run with the current Python interpreter; otherwise the path is executed directly. |
| `DSH_HOME` | `~/.dsh` | Base directory for DeepSeek Harness profiles and the default `<DSH_HOME>/bridge-logs` location. |
| `DSH_PROFILE` | `headless` | Profile passed to workers as `--profile <name>` and used by `dsh_health` to locate `<DSH_HOME>/profiles/<name>/cordis.patch.yml`. |
| `DSH_BRIDGE_LOGS_DIR` | `<DSH_HOME>/bridge-logs` | Directory for worker/swarm logs and status JSON, and the directory read by `watch-dsh`. Overrides the `DSH_HOME`-derived location. |

Set the same `DSH_HOME` / `DSH_BRIDGE_LOGS_DIR` values for the MCP server and `watch-dsh` if you customize locations. Restart Antigravity after changing environment variables for the MCP server.

## Security & Privacy

- **Disjoint file ownership:** Parallel workers share the same repository. Give each writable worker a disjoint set of files or modules, enable `isolate_worktrees: true` for automatic per-worker git worktrees/branches, or use separate clones, and use `permission_mode: "read-only"` for audits. Without isolation the bridge warns when multiple writable workers share a `cwd`, but it does not lock files. Agentic and swarm runs default to `approval_policy: "never"`; constrain permissions and review diffs and test results before merging.
- **No secrets in prompts:** Prompts, tool inputs/outputs, errors, and final answers may be written to local logs. Never put API keys, access tokens, passwords, private keys, or sensitive customer data in prompts or task descriptions. Keep credentials in DeepSeek Harness/Antigravity configuration, and inspect `cordis.patch.yml` and `.bak` files before sharing or committing them after sync or bootstrap.
- **Local logs and dashboard:** By default, logs and telemetry stay in `~/.dsh/bridge-logs` (or `DSH_BRIDGE_LOGS_DIR`). Files include `latest.log`, `latest-status.json`, `workers/*.log`, `workers/*.json`, `swarms/*.json`, temporary `overlays/*.yml` model/provider patches (deleted after each run), and isolated git worktrees under `worktrees/<swarm_id>/`; worker records are pruned to the most recent 30, while worktrees are removed only by `dsh_worktree_cleanup`. The bridge itself performs local stdio/process orchestration and does not send telemetry to third parties. DeepSeek Harness makes its own provider connections using your DSH configuration. The optional `watch.py --web` dashboard serves logs over HTTP and binds to `127.0.0.1` by default; keep it on loopback and restrict permissions on the logs directory, deleting old logs and worktrees when no longer needed.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `dsh_health` reports the executable is missing | Install DeepSeek Harness or set `DSH_CMD` to a runnable executable, wrapper, or `.py` entry point. Confirm the path is accessible to the same user account that launches Antigravity. |
| `/dsh` tools do not appear in Antigravity | Validate the MCP config JSON, use an absolute path to `src/agy_dsh_bridge/mcp_server.py` in manual configs, confirm Python is 3.10+, and restart Antigravity. |
| Headless profile patch is missing | Run `python src/agy_dsh_bridge/sync.py --bootstrap-headless --profile all`. You can also initialize the profile with `dsh --profile headless --help`. Check `DSH_HOME` and `DSH_PROFILE`. |
| Skill sync finds no plugins | Pass `--plugins-dir <DIR>` pointing at the Antigravity plugins folder and use `--dry-run`. Each synced skill needs a `SKILL.md` with valid frontmatter containing `name` and `description`; skill names must use lowercase letters, digits, and hyphens. |
| Worker shows `STALLED!` | The worker has emitted no events for 45s or is in a long-running step. Inspect its log under `workers/`. Set `idle_timeout_seconds` to a positive value to abort idle workers automatically. |
| Run shows `INTERRUPTED` | The bridge process exited before recording completion. Inspect `workers/` and `swarms/` logs, then rerun or use `dsh_resume` with the original `session_id` and matching `cwd`. |
| Runner times out | Increase `timeout_seconds` (maximum 1800) or set `idle_timeout_seconds` to stop stuck workers sooner. Timeout cleanup terminates the process tree best-effort; wrappers that detach child processes must keep them in the same process tree/session. |
| Worker idle-times out repeatedly | Raise `idle_timeout_seconds`, or set `retry_on_idle` (1-2) so the worker automatically resumes its session after an idle timeout. Check the worker log to see whether it is genuinely waiting on a long-running step. |
| Worktree isolation fails or is skipped | Confirm `git` is on `PATH` and the swarm `cwd` is inside a git repository with a valid `base_ref`. Creation errors roll back any worktrees already created and abort the swarm before workers start. |
| Worktrees remain after a swarm | Expected: isolated worktrees and `dsh/<swarm_id>/*` branches are kept for review. Merge or cherry-pick what you need, then call `dsh_worktree_cleanup(cwd=..., swarm_id=..., delete_branches=true|false)`. |
| `dsh_wait` returns while the swarm is still running | That is normal: it waited up to `max_wait_seconds` (default 120, max 150) and returned live JSON status. Call `dsh_wait` again with the same `job_id`, or inspect with `dsh_status`. |
| Model or provider override has no effect | Verify the `model`/`provider` names match your DeepSeek Harness configuration and that the run/task arguments were passed. Overlays temporarily replace the `agent-default-model` block; omitting `provider` preserves the one from the headless patch. |
| Dashboard waits forever for a run | Confirm `watch-dsh` and the MCP server resolve the same logs directory. Use `--logs-dir <DIR>` or set `DSH_BRIDGE_LOGS_DIR` consistently, and start a `/dsh` task first. |
| `--web` dashboard port is already in use | Pass another `--port` (for example `--port 8766`) or stop the process using the port. Use `--no-open` to avoid launching a browser automatically. |
| Token, cache, or speed stats are missing | Usage appears after DeepSeek Harness emits `step_end` usage events in its JSON stream. Verify the `DSH_CMD` target is a compatible DSH build and that custom wrappers do not swallow stdout. |

## Contributing & License

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup and contribution guidelines, and [CHANGELOG.md](CHANGELOG.md) for release history.

Released under the [MIT License](LICENSE).
