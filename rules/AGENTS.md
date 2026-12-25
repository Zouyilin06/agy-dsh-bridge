# DSH Bridge Guardrails

When the `agy-dsh-bridge` plugin is enabled, apply these rules to every delegation:

- Never pass secrets, API keys, or credentials inside delegated prompts or worker task descriptions. Reference environment variables or credential stores by name only.
- For parallel swarms, enforce disjoint file ownership across workers, or set `permission_mode='read-only'` for read-only tasks. Never let two writable workers edit overlapping files or share one writable checkout.
- For parallel writable swarms, recommend `isolate_worktrees: true` so each writable worker runs in its own git worktree and branch, and clean up afterward with `dsh_worktree_cleanup`.
- For long swarms (expected to exceed 2 minutes), prefer `dsh_swarm_start` followed by `dsh_wait` (with `max_wait_seconds` at or below 150) and poll or monitor with `dsh_status` instead of blocking on a synchronous `dsh_swarm` call.
- Before concluding, review `git diff --stat` and the verification output (tests, build, lint) for the delegated changes. Do not accept unverified or out-of-scope edits.
- Do not invoke `dsh_swarm` for trivial one-step edits; use a single `dsh_run` or edit directly instead.
- Treat planner context as a budget. Start each major task in a fresh Antigravity thread; when a thread reaches roughly 60k-80k prompt tokens or finishes a major phase, write a compact handoff (goal, decisions, changed files, next step, verification, open questions) and continue in a new thread. Do not paste raw logs, screenshots, or complete file dumps into the planner.
- Keep one model family per long thread. Start a fresh thread after a model/tier switch rather than switching inside a 100k+ token context, which commonly causes a cold-prefill.
- Route bulky reads and test output to DSH workers with narrow scopes and paths, not giant inline context. Use swarms only for genuinely independent work: every worker/subagent pays its own startup and tool-schema prompt overhead.
- For token-spending decisions, use the raw-ledger report (`agy-dsh-audit` / `python -m agy_dsh_bridge.token_audit`) rather than a standing ccusage screenshot. Treat a `skipped N inputs` warning as an incomplete-report error, and keep pricing mode fixed when comparing dollar costs.
