# Contributing

Contributions are welcome. Keep changes focused, cross-platform, privacy-safe, and dependency-free at runtime.

## Development Setup

- Python 3.10 or newer.
- Zero runtime dependencies: bridge code must use the Python standard library only.
- Run commands from the repository root. Substitute `python3` or `py -3` if `python` is not your Python 3.10+ interpreter.

No install step is required to run the bridge or tests from source. Optionally, create an isolated virtual environment:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
```

## Running Tests and Checks

Compile sources and tests, then run the `unittest` suite:

```bash
python -m compileall -q src tests
python -m unittest discover -s tests -v
```

CI runs the same commands on Ubuntu, Windows, and macOS with Python 3.10, 3.12, and 3.13. Keep tests hermetic: use `tempfile` directories, temporary environment overrides, and fakes/mocks instead of a real DeepSeek Harness installation or network access.

## Project Layout

| Path | Responsibility |
| --- | --- |
| `src/agy_dsh_bridge/mcp_server.py` | JSON-RPC 2.0 MCP stdio server, tool schemas, worker and swarm orchestration. |
| `src/agy_dsh_bridge/discovery.py` | DeepSeek Harness discovery, environment resolution, PID liveness, process-tree termination. |
| `src/agy_dsh_bridge/telemetry.py` | Live event tracking, token/cache/speed accounting, atomic status writes, liveness reconciliation. |
| `src/agy_dsh_bridge/jobs.py` | Thread-safe async job registry, wait events, cancellation, and active-process tracking. |
| `src/agy_dsh_bridge/overlays.py` | Temporary Cordis `--patch` model/provider overlays and cleanup. |
| `src/agy_dsh_bridge/worktrees.py` | Git worktree isolation, diff inspection, and cleanup for swarms. |
| `src/agy_dsh_bridge/presets.py` | Skill-catalog preset definitions and include/exclude resolution. |
| `src/agy_dsh_bridge/token_audit.py` | Read-only raw-ledger token health report and context-budget warnings. |
| `src/agy_dsh_bridge/watch.py` | ASCII live dashboard for single runs, agentic runs, and swarms. |
| `src/agy_dsh_bridge/web_watch.py` | Zero-dependency loopback HTTP/SSE browser dashboard. |
| `src/agy_dsh_bridge/sync.py` | Antigravity skill and public HTTP MCP sync, managed Cordis patch updates, headless bootstrap. |
| `src/agy_dsh_bridge/installer.py` | Native plugin bundle installer and global MCP registration. |
| `tests/` | `unittest` test suite discovered by `python -m unittest discover -s tests -v`. |
| `.github/workflows/ci.yml` | Cross-platform CI matrix. |

## Code Guidelines

- Use only the Python standard library for runtime code and tests; do not add third-party runtime dependencies.
- Support Python 3.10+ syntax and APIs; do not rely on features added in later versions.
- Prefer `pathlib`, `os.path`, and explicit platform checks over shell-specific commands or hardcoded path separators.
- Keep MCP stdout clean: only JSON-RPC messages may be written to stdout. Send diagnostics to stderr or log files.
- Preserve graceful cleanup of worker process trees on both Windows and POSIX, and keep status writes atomic.
- Keep the dashboard resilient to partial, stale, or malformed status JSON.
- Add or update tests for behavior changes, including edge cases such as invalid input, missing executables, timeouts, and dead bridge PIDs.
- Update `README.md` and `CHANGELOG.md` when behavior, setup, or user-facing workflows change.

## Commit Messages

Use Conventional Commits in the form `<type>(<scope>): <summary>`:

- `feat`: a new capability
- `fix`: a bug fix
- `docs`: documentation only
- `test`: tests only
- `ci`: workflow or CI changes
- `refactor`: internal restructuring without behavior changes
- `chore`: maintenance and tooling

Write the summary in the imperative mood. Mark incompatible changes with `!` after the type/scope or a `BREAKING CHANGE:` footer. Examples:

```text
feat(swarm): add per-worker idle timeout
fix(watch): reconcile stale bridge PIDs
ci: add Python 3.13 to the test matrix
```

## Privacy Checklist

Before opening a pull request, confirm:

- [ ] No usernames, personal paths, email addresses, private URLs, private model names, or account identifiers appear in code, tests, fixtures, docs, comments, or examples.
- [ ] No API keys, tokens, passwords, cookies, private keys, real prompts, or real transcripts are included.
- [ ] Tests derive user-specific locations from environment variables, `Path.home()`, or temporary directories, and use placeholders such as `<REPO_ROOT>` or `<DIR>` in documentation.
- [ ] Local-only files such as `cordis.patch.yml`, `*.bak`, `.env*`, `bridge-logs/`, `logs/`, and worker/swarm logs are not staged or committed.
- [ ] The diff contains only intended source, test, and documentation changes, with no generated caches or artifacts.
- [ ] Platform-specific behavior has been considered for Windows, macOS, and Linux.

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
