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
        MCP["mcp_server.py<br/>MCP stdio server + tool routing"]
        TRACK["telemetry.py<br/>LiveTracker + usage stats + liveness"]
        DISC["discovery.py<br/>DSH resolution + process-tree kill"]
        WATCH["watch.py<br/>watch-dsh ASCII dashboard"]
        SYNC["sync.py / installer.py<br/>skill/MCP sync + profile bootstrap"]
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
    MCP --> STANDARD
    MCP --> AGENTIC
    MCP --> SWARM
    STANDARD --> TRACK
    AGENTIC --> TRACK
    SWARM --> TRACK
    TRACK --> LOGS
    TRACK -.->|"progress notifications"| MCP
    SYNC -.->|"managed profile patch"| PROFILE
    LOGS --> WATCH
```

## Key Features

- **Zero-dependency Python 3.10+ stdlib:** The MCP stdio server, discovery helpers, telemetry tracker, installer, sync tool, and dashboard use only the Python standard library.
- **`/dsh` standard, agentic, and swarm modes:** Run one direct worker, one autonomous plan/implement/verify/fix worker, or a parallel swarm of up to 8 workers (default concurrency: 4).
- **Windows/POSIX process-tree timeout and idle timeout guard:** Enforces total and optional idle timeouts, then terminates the worker process tree with `taskkill /F /T` on Windows or process-group `SIGKILL` on POSIX.
- **PID liveness reconciliation (`STALLED!` / `INTERRUPTED`):** Reconciles status files against live bridge PIDs so stale records show `INTERRUPTED`; live workers with no events for 45s are highlighted as `STALLED!`.
- **Live multi-worker monitor:** `watch-dsh` renders an ASCII dashboard with per-worker state, elapsed/idle time, steps, tool calls, tokens, cache hit %, and output tok/s, plus aggregate swarm throughput.
- **Cross-platform skill/MCP sync and headless bootstrap:** `sync.py` validates and syncs Antigravity skills into a managed Cordis profile block, can mount OAuth-free public HTTP MCP servers on demand, and can bootstrap the DeepSeek Harness headless profile.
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

- `--with-public-mcp` mounts OAuth-free HTTP MCP servers declared by Antigravity plugins with on-demand tool loading; OAuth-gated servers are skipped.
- `--copy-depth0` mirrors root-level `SKILL.md` folders into `<DSH_HOME>/skills/<name>/`.
- `--include` / `--exclude` filter plugin folder names; `--plugins-dir` / `--dsh-home` override default locations.
- `--remove --profile all` removes the managed sync block.

Review the generated patch and `.bak` files before committing or sharing them.

## Usage

Antigravity prompt workflows map to the bridge's MCP tools: `dsh_run`, `dsh_swarm`, `dsh_resume`, `dsh_status`, and `dsh_health`.

| Workflow | Behavior | Parallelism |
| --- | --- | --- |
| `/dsh <task>` | Standard single worker; executes the prompt directly with the headless profile. | 1 worker |
| `/dsh agentic <task>` | Adds autonomous plan/implement/verify/fix instructions and defaults `approval_policy` to `never`. | 1 worker |
| `/dsh swarm <tasks>` | Splits independent tasks across concurrent workers (agentic mode by default), each with its own session, log, and usage stats. | Up to 8 workers; default `max_parallel` is 4 |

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
- Swarm tasks accept `label`, `prompt`, optional `cwd`, `permission_mode`, `add_dirs`, and per-worker `idle_timeout_seconds`.
- Agentic and swarm runs default to `approval_policy: "never"`. Use `permission_mode: "read-only"` for audits and constrain writable workers to disjoint files or separate worktrees.

MCP tools:

| Tool | Purpose |
| --- | --- |
| `dsh_run` | Run one worker with `mode="standard"` or `mode="agentic"`; supports `session_id`, permissions, extra directories, and timeouts. |
| `dsh_swarm` | Run 1-8 independent tasks concurrently and return aggregate stats plus per-worker summaries and session IDs. |
| `dsh_resume` | Send follow-up instructions to an existing session; `cwd` must match the original session. |
| `dsh_status` | Return reconciled status for the latest single run, active workers, and latest swarm. |
| `dsh_health` | Check DeepSeek Harness discovery, profile patch, logs directory, and Python runtime details. |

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

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `DSH_CMD` | Auto-discovered | Explicit DeepSeek Harness executable or wrapper. A value ending in `.py` is run with the current Python interpreter; otherwise the path is executed directly. |
| `DSH_HOME` | `~/.dsh` | Base directory for DeepSeek Harness profiles and the default `<DSH_HOME>/bridge-logs` location. |
| `DSH_PROFILE` | `headless` | Profile passed to workers as `--profile <name>` and used by `dsh_health` to locate `<DSH_HOME>/profiles/<name>/cordis.patch.yml`. |
| `DSH_BRIDGE_LOGS_DIR` | `<DSH_HOME>/bridge-logs` | Directory for worker/swarm logs and status JSON, and the directory read by `watch-dsh`. Overrides the `DSH_HOME`-derived location. |

Set the same `DSH_HOME` / `DSH_BRIDGE_LOGS_DIR` values for the MCP server and `watch-dsh` if you customize locations. Restart Antigravity after changing environment variables for the MCP server.

## Security & Privacy

- **Disjoint file ownership:** Parallel workers share the same filesystem. Give each writable worker a disjoint set of files or modules, or use separate clones/worktrees, and use `permission_mode: "read-only"` for audits. The bridge warns when multiple writable workers share a `cwd`, but it does not lock files. Agentic and swarm runs default to `approval_policy: "never"`; constrain permissions and review diffs and test results before merging.
- **No secrets in prompts:** Prompts, tool inputs/outputs, errors, and final answers may be written to local logs. Never put API keys, access tokens, passwords, private keys, or sensitive customer data in prompts or task descriptions. Keep credentials in DeepSeek Harness/Antigravity configuration, and inspect `cordis.patch.yml` and `.bak` files before sharing or committing them after sync or bootstrap.
- **Local logs:** By default, logs and telemetry stay in `~/.dsh/bridge-logs` (or `DSH_BRIDGE_LOGS_DIR`). Files include `latest.log`, `latest-status.json`, `workers/*.log`, `workers/*.json`, and `swarms/*.json`; worker records are pruned to the most recent 30. The bridge itself performs local stdio/process orchestration and does not send telemetry to third parties. DeepSeek Harness makes its own provider connections using your DSH configuration. Restrict permissions on the logs directory and delete old logs when no longer needed.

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
| Dashboard waits forever for a run | Confirm `watch-dsh` and the MCP server resolve the same logs directory. Use `--logs-dir <DIR>` or set `DSH_BRIDGE_LOGS_DIR` consistently, and start a `/dsh` task first. |
| Token, cache, or speed stats are missing | Usage appears after DeepSeek Harness emits `step_end` usage events in its JSON stream. Verify the `DSH_CMD` target is a compatible DSH build and that custom wrappers do not swallow stdout. |

## Contributing & License

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup and contribution guidelines, and [CHANGELOG.md](CHANGELOG.md) for release history.

Released under the [MIT License](LICENSE).
