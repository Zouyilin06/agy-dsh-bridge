---
name: dsh
description: Delegate work to DeepSeek Harness via /dsh, /dsh agentic, and /dsh swarm using the agy-dsh-bridge MCP tools for standard, autonomous, and parallel execution.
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
| `dsh_run` | Run one DeepSeek Harness worker. | `prompt`, `cwd`; optional `mode` (`standard` or `agentic`), `session_id`, `permission_mode`, `approval_policy`, `add_dirs`, `timeout_seconds`, `idle_timeout_seconds` |
| `dsh_swarm` | Run independent tasks concurrently across multiple workers. | `tasks` (each with `label` and `prompt`, plus optional `cwd`, `permission_mode`, `add_dirs`, `idle_timeout_seconds`); optional default `cwd`, `mode` (default `agentic`), `permission_mode`, `approval_policy`, `max_parallel` (default 4, max 8), `timeout_seconds`, `idle_timeout_seconds` |
| `dsh_resume` | Send follow-up instructions or review fixes to an existing session. | `session_id`, `prompt`, `cwd` (must match the session's recorded working directory); optional `mode` (default `standard`), `timeout_seconds`, `idle_timeout_seconds` |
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

## Timeouts and idle handling

- `timeout_seconds` is the wall-clock limit per worker. The default is 600 seconds and the maximum is 1800 seconds.
- `idle_timeout_seconds` aborts a worker when no output arrives for that many seconds. The default is `0`, which disables idle timeout.
- Set a nonzero `idle_timeout_seconds` (for example, `300`) for long unattended runs or swarms so stalled workers fail fast and release swarm slots. Keep it below the wall-clock timeout.
- In `dsh_swarm`, set `idle_timeout_seconds` at the swarm level and/or per task as needed.
- Use `dsh_status` to watch elapsed time and idle/stall warnings.

## Parallel safety

Before launching a swarm, assign ownership explicitly and write the boundaries into every prompt.

### Disjoint ownership and git worktrees for writable workers

- Assign every writable file, directory, and generated artifact to at most one worker. State owned paths in each prompt and forbid edits outside them.
- Assign shared files, lockfiles, schemas, and generated outputs to a single owner, or resolve them serially.
- For parallel writable workers, give each worker its own `git worktree` and branch so working trees, index state, and build outputs are isolated. For example, from the repository root:

  ```sh
  git worktree add ../wt-<label> -b dsh/<label> <base-ref>
  ```

- Set each worker's `cwd` to its own worktree path, not the shared repository root. Do not pass `add_dirs` that point into another worker's checkout.
- Never run two writable workers against the same checkout or overlapping paths, and avoid concurrent git write operations (commit, checkout, merge, rebase) in the same worktree.
- After review, integrate and merge worker branches serially in the planner/reviewer step, then remove temporary worktrees when done.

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

In the final handoff, report token, cache, and speed stats from the tool results or `dsh_status`: input/output/total tokens, cache hit %, and token speed (tok/s), plus elapsed time and any failed or timed-out workers. For swarms, include per-worker summaries and aggregate stats.

## Prompt hygiene

- Never include secrets, API keys, or credentials in delegated prompts; reference environment variables or credential stores by name only.
- Keep prompts self-contained: include relevant background, owned paths, constraints, acceptance criteria, and verification commands.
