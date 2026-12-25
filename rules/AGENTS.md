# DSH Bridge Guardrails

When the `agy-dsh-bridge` plugin is enabled, apply these rules to every delegation:

- Never pass secrets, API keys, or credentials inside delegated prompts or worker task descriptions. Reference environment variables or credential stores by name only.
- For parallel swarms, enforce disjoint file ownership across workers, or set `permission_mode='read-only'` for read-only tasks. Never let two writable workers edit overlapping files or share one writable checkout.
- For parallel writable swarms, recommend `isolate_worktrees: true` so each writable worker runs in its own git worktree and branch, and clean up afterward with `dsh_worktree_cleanup`.
- For long swarms (expected to exceed 2 minutes), prefer `dsh_swarm_start` followed by `dsh_wait` (with `max_wait_seconds` at or below 150) and poll or monitor with `dsh_status` instead of blocking on a synchronous `dsh_swarm` call.
- Before concluding, review `git diff --stat` and the verification output (tests, build, lint) for the delegated changes. Do not accept unverified or out-of-scope edits.
- Do not invoke `dsh_swarm` for trivial one-step edits; use a single `dsh_run` or edit directly instead.
