# DSH Bridge Guardrails

When the `agy-dsh-bridge` plugin is enabled, apply these rules to every delegation:

- Never pass secrets, API keys, or credentials inside delegated prompts or worker task descriptions. Reference environment variables or credential stores by name only.
- For parallel swarms, enforce disjoint file ownership across workers, or set `permission_mode='read-only'` for read-only tasks. Never let two writable workers edit overlapping files or share one writable checkout.
- Before concluding, review `git diff --stat` and the verification output (tests, build, lint) for the delegated changes. Do not accept unverified or out-of-scope edits.
- Do not invoke `dsh_swarm` for trivial one-step edits; use a single `dsh_run` or edit directly instead.
