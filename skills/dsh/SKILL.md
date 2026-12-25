---
name: dsh
description: Delegate work to DeepSeek Harness via /dsh, /dsh agentic, and /dsh swarm using the agy-dsh-bridge MCP tools for standard, autonomous, parallel, and long-running async swarm execution.
---

# DSH Bridge

Use the `agy-dsh-bridge` MCP server to delegate coding, research, build, and test work from Google Antigravity to DeepSeek Harness.

## Role split

- **Google Antigravity (planner/reviewer):** Clarifies scope and acceptance criteria, inspects relevant context, splits work, assigns file ownership, writes self-contained prompts, monitors progress, reviews changes and verification output, integrates results, and reports final status.
- **DeepSeek Harness (executor):** Runs the delegated task in the target workspace through the headless profile, edits files, runs commands and tests, and returns a summary, session ID, and usage stats.

The planner remains responsible for final acceptance. Do not delegate planning or merge decisions to the executor, and do not accept changes without reviewing them.

## MCP server and tools

- **Server name:** `agy-dsh-bridge`
- **Legacy note:** A manually configured entry named `dsh-bridge` may point to the same bridge. Prefer `agy-dsh-bridge` in new configurations.

| Tool | Purpose | Key inputs |
| --- | --- | --- |
| `dsh_run` | Run one DeepSeek Harness worker. | `prompt`, `cwd`; optional `mode` (`standard` or `agentic`), `session_id`, `permission_mode`, `approval_policy`, `add_dirs`, `timeout_seconds`, `idle_timeout_seconds`, `model`, `provider`, `retry_on_idle` |
| `dsh_swarm` | Run independent tasks concurrently across multiple workers and block until the swarm finishes. | `tasks` (each with `label` and `prompt`, plus optional `cwd`, `permission_mode`, `add_dirs`, `idle_timeout_seconds`, `model`, `provider`, `retry_on_idle`); optional default `cwd`, `mode` (default `agentic`), `permission_mode`, `approval_policy`, `max_parallel` (default 4, max 8), `timeout_seconds`, `idle_timeout_seconds`, `model`, `provider`, `retry_on_idle`, `isolate_worktrees` (default `false`), `base_ref` (default `HEAD`) |
| `dsh_swarm_start` | Start a swarm asynchronously in the background. Returns immediately with a `swarm_id`. | Same inputs as `dsh_swarm` |
| `dsh_wait` | Wait for a background swarm job, returning its report when done or live reconciled status while still running. | `job_id` (the `swarm_id` from `dsh_swarm_start`); optional `max_wait_seconds` (default 120, capped at 150) |
| `dsh_cancel` | Cancel a running worker, swarm, or background job and terminate its process tree. | `target_id` (a `worker_id`, `swarm_id`, or background `job_id`) |
| `dsh_worktree_cleanup` | Remove the git worktrees created for a swarm, optionally deleting their branches. | `cwd` (any directory inside the repo), `swarm_id`; optional `delete_branches` (default `false`) |
| `dsh_resume` | Send follow-up instructions or review fixes to an existing session. | `session_id`, `prompt`, `cwd` (must match the session's recorded working directory); optional `mode` (default `standard`), `timeout_seconds`, `idle_timeout_seconds`, `model`, `provider`, `retry_on_idle` |
| `dsh_status` | Inspect live status for the latest run, active workers, and latest swarm, including elapsed time, idle/stall warnings, tokens, cache hit %, and speed. | None |
| `dsh_health` | Check whether the DeepSeek Harness executable and headless profile configuration are ready. | None |

Run `dsh_health` once before first use, or when a run fails unexpectedly.

## Modes

### Standard mode: `/dsh <task>`

Use for a well-scoped task that one worker can complete in a single pass without an autonomous plan/verify/fix loop.

- Call `dsh_run` with `mode="standard"` (the default).
- Use `permission_mode="read-only"` for audits and research, or `permission_mode="workspace-write"` when the worker must edit files.
- Give precise instructions, owned paths, and the verification command to run.

### Agentic mode: `/dsh agentic <task>`

Use when the worker should operate autonomously end-to-end: inspect, plan internally, implement, run checks, diagnose failures, and fix until verification passes.

- Call `dsh_run` with `mode="agentic"`.
- Agentic mode prepends autonomous execution instructions and defaults `approval_policy` to `never`; set it explicitly if a different policy is required.
- Still provide acceptance criteria and verification commands in the prompt, then review the returned diff and verification output.

### Swarm mode: `/dsh swarm <task>`

Use only when the work decomposes into independent tasks, such as disjoint module edits, multi-target refactors or tests, or parallel read-only audits.

- Call `dsh_swarm` with a `tasks` list containing one worker per independent unit.
- Keep worker prompts self-contained and specify each worker's owned paths and deliverables.
- Do not use `dsh_swarm` for trivial one-step edits or tightly coupled sequential steps; use a single `dsh_run`, direct edit, or `dsh_resume` instead.
- Review and integrate worker results serially.
- Override `model` and/or `provider` per worker in each task entry (or set swarm-wide defaults) to route different tasks to different models or providers. The same overrides apply to `dsh_run` and `dsh_resume`.
- Set `isolate_worktrees: true` on `dsh_swarm`/`dsh_swarm_start` to automatically give each writable worker its own git worktree and branch under the bridge logs directory (`<logs>/worktrees/<swarm_id>/<idx>-<label>`, branch `dsh/<swarm_id>/<idx>-<label>`), based on `base_ref` (default `HEAD`). Read-only workers stay in the shared checkout. Use `dsh_worktree_cleanup` with the swarm's `cwd` and `swarm_id` after integrating results; set `delete_branches: true` to delete the temporary branches too.
- Set `retry_on_idle` (swarm-wide and/or per task, default `0`, capped at `2`) to automatically resume a worker after an idle timeout before marking it failed.

#### Async swarm workflow: `dsh_swarm_start` -> `dsh_wait` -> `dsh_status`/`dsh_cancel`

For long swarms (expected to exceed about 2 minutes), do not hold a single blocking `dsh_swarm` call. Start the swarm asynchronously and poll it:

1. Call `dsh_swarm_start` with the same arguments as `dsh_swarm` (including `isolate_worktrees: true` for writable workers). It returns immediately with `swarm_id`, `status`, `total_workers`, `mode`, `isolate_worktrees`, and `logs_dir`.
2. Call `dsh_wait` with `job_id` set to the returned `swarm_id` and `max_wait_seconds` at or below `150` (default `120`).
   - If the swarm finished, `dsh_wait` returns the full swarm report, including per-worker summaries, session IDs, and aggregate token/cache/speed stats.
   - If it is still running when the wait expires, `dsh_wait` returns live reconciled JSON status with `done: false`, worker states, elapsed time, and counts.
3. While still running, call `dsh_status` to inspect progress and idle/stall warnings, then call `dsh_wait` again to continue waiting. Repeat until `dsh_wait` returns the final report.
4. If a worker or the whole swarm goes off track or must stop, call `dsh_cancel` with the `swarm_id` or a specific `worker_id`; the process tree is terminated.
5. After integration, remove isolated worktrees with `dsh_worktree_cleanup`.

## Timeouts and idle handling

- `timeout_seconds` is the wall-clock limit per worker. The default is 600 seconds and the maximum is 1800 seconds.
- `idle_timeout_seconds` aborts a worker when no output arrives for that many seconds. The default is `0`, which disables idle timeout.
- Set a nonzero `idle_timeout_seconds` (for example, `300`) for long unattended runs or swarms so stalled workers fail fast and release swarm slots. Keep it below the wall-clock timeout.
- In `dsh_swarm`, set `idle_timeout_seconds` at the swarm level and/or per task as needed.
- `retry_on_idle` automatically resumes a worker after an idle timeout, up to the configured retry count (default `0`, capped at `2`). It is available on `dsh_run`, `dsh_swarm`/`dsh_swarm_start` (swarm-wide and per task), and `dsh_resume`, and combines with `idle_timeout_seconds`.
- Use `dsh_status` to watch elapsed time and idle/stall warnings.

## Parallel safety

Before launching a swarm, assign ownership explicitly and write the boundaries into every prompt.

### Disjoint ownership and git worktrees for writable workers

- Assign every writable file, directory, and generated artifact to at most one worker. State owned paths in each prompt and forbid edits outside them.
- Assign shared files, lockfiles, schemas, and generated outputs to a single owner, or resolve them serially.
- For parallel writable workers, prefer setting `isolate_worktrees: true` on `dsh_swarm` or `dsh_swarm_start`. The bridge then automatically creates one `git worktree` and branch per writable worker (recording the `worktree` path and branch in the swarm/worker status) and sets each writable worker's `cwd` to its isolated checkout, so working trees, index state, and build outputs do not collide. Swarm results include the `swarm_id` needed for cleanup.
- If you need manual isolation instead, give each worker its own `git worktree` and branch. For example, from the repository root:

  ```sh
  git worktree add ../wt-<label> -b dsh/<label> <base-ref>
  ```

- With manual isolation, set each worker's `cwd` to its own worktree path, not the shared repository root. Do not pass `add_dirs` that point into another worker's checkout.
- Never run two writable workers against the same checkout or overlapping paths, and avoid concurrent git write operations (commit, checkout, merge, rebase) in the same worktree.
- After review, integrate and merge worker branches serially in the planner/reviewer step, then remove temporary worktrees when done. For automatic swarm worktrees, call `dsh_worktree_cleanup` with the repo `cwd` and `swarm_id` (and `delete_branches: true` if the temporary `dsh/<swarm_id>/*` branches should be deleted).

### Read-only sharing safety

- Multiple read-only workers may share the same checkout only when each runs with `permission_mode="read-only"` and its prompt forbids file, repository, and external-state mutation.
- If a task runs builds, tests, formatters, or generators that write caches or artifacts, do not share the primary checkout: isolate it in a separate worktree or serialize the task.
- `permission_mode="read-only"` is a guardrail, not proof: verify with `git diff --stat` that read-only workers produced no changes.

## Review, resume, and acceptance

1. Review the worker summary and `dsh_status` output, including any stall or timeout warnings.
2. Inspect `git diff --stat` in each worker's checkout or worktree before accepting changes to confirm the changed files match the assigned scope.
3. Review the relevant diff content and verification output (tests, builds, linters) before concluding. Reject or send back out-of-scope or unverified changes.
4. For follow-up fixes, call `dsh_resume` with the exact `session_id`, the original `cwd`, and concrete review feedback.
5. For swarms, integrate accepted changes serially and rerun combined verification after integration.

## Monitoring and reporting stats

Use the live monitor alongside long runs and swarms:

- **Windows:** `bin/watch-dsh.cmd`
- **macOS/Linux:** `bin/watch-dsh.sh`
- **Cross-platform Python:** `python -m agy_dsh_bridge.watch` (with the package installed or `agy_dsh_bridge` available on `PYTHONPATH`)
- **Web dashboard:** `python -m agy_dsh_bridge.watch --web` (or pass `--web` to the wrapper scripts) launches the local HTTP/SSE dashboard on `127.0.0.1:8765` by default; configure it with `--host`, `--port`, and `--no-open` (do not open a browser).
- **Single worker log:** `python -m agy_dsh_bridge.watch --worker <ID_OR_LABEL>` prints the last 60 lines of the newest matching worker log and exits.

In the final handoff, report token, cache, and speed stats from the tool results or `dsh_status`: input/output/total tokens, cache hit %, and token speed (tok/s), plus elapsed time and any failed or timed-out workers. For swarms, include per-worker summaries and aggregate stats.

## Skill sync presets

`sync.py` (or `agy-dsh-sync`) supports `--preset minimal|coding|science|full` to control which Antigravity plugins are synced into the managed profile block:

- `full` (default): include all discovered Antigravity plugins.
- `minimal`: lean coding preset excluding heavy domain packs (animation, chemistry, genomics, scientific literature, structural biology, science overview, mumo, android CLI).
- `coding`: developer, infra, browser, and docs plugins, excluding media and science packs.
- `science`: scientific research plugins plus Gemini API docs.

Use `--list-presets` to print the available presets. Explicit `--include`/`--exclude` filters combine with the preset (explicit includes override the preset include list; excludes are merged). For example:

```sh
python src/agy_dsh_bridge/sync.py --preset minimal --dry-run
python src/agy_dsh_bridge/sync.py --preset coding --profile all
```

## Context budget and handoff

The Antigravity planner's prompt is charged again on every model call. A few long-lived threads can dominate total usage even when each delegated worker is efficient. Keep the planner's context deliberately small:

- **Start fresh for each task or major phase.** Do not resume a multi-day thread just for convenience. When a thread reaches roughly 60k-80k prompt tokens, or before switching to an unrelated task, write a compact handoff and continue in a new thread.
- **Handoff contents:** goal, decisions already made, files/paths changed, exact next step, verification still needed, and unresolved questions. Do not carry raw logs, screenshots, full file dumps, or tool transcripts into the new thread.
- **Keep one model family per long thread.** If a different model/tier is needed for a turn, expect a cold context prefill. Start a new thread with the handoff instead of switching mid-thread at high context.
- **Keep bulky output out of the planner.** Run large searches, tests, and repetitive edits through a scoped DSH worker, or save the full output to a file and give the planner only the relevant paths/summary. Prefer a few precisely scoped workers; every subagent starts with its own prompt/tool-schema overhead.
- **Use premium tiers deliberately.** Reserve the higher-priced model tiers for work that needs them; use a cheaper suitable route for routine searches/summaries when acceptance holds.
- **Check the raw ledger.** Run `agy-dsh-audit` (or `python -m agy_dsh_bridge.token_audit`) for the daily per-agent report: calls, prompt per call, cache hit, uncached input, session concentration, reread factor, and guardrail warnings. It reads local raw logs only. A ccusage `skipped N inputs` warning means the total is incomplete; do not treat it as a saving.

## Prompt hygiene

- Never include secrets, API keys, or credentials in delegated prompts; reference environment variables or credential stores by name only.
- Keep prompts self-contained: include relevant background, owned paths, constraints, acceptance criteria, and verification commands.
