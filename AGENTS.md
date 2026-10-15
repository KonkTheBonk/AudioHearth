# AGENTS.md

## Codex project setup

This is the entry point for Codex instructions. Keep Codex workflows and project memory separate from Claude's
`CLAUDE.md`. Do not add Codex process rules to that file or require it as Codex's instruction source.

Read [docs/codex/PROJECT_MEMORY.md](docs/codex/PROJECT_MEMORY.md) at the start of a project task. It contains durable
decisions and evidence, not a transcript. Consult [the hardening plan](docs/specs/2026-10-release-hardening.md)
when dispatching workers or reviewing that batch. `README.md` describes user-facing behavior and `PIPELINE.md`
describes the pipeline. Verify architecture details against current code; historical notes can become stale.

## Commands and test isolation

**User rule (2026-10-10): only the coordinator triggers test runs.** Independent worker chats must not execute
tests (including fixture/unit tests), access GPUs, probe GPU hardware, launch inference/model services, or run
automated package/smoke checks. Workers may write tests and inspect code statically, then hand the exact commands
and prerequisites to the coordinator. This supersedes earlier worker prompts that authorized running tests. Report
any tests completed before the rule separately; do not claim unexecuted tests passed. Do not enable automatic test
runs in a worker's PR/commit workflow. Coordinator testing remains isolated and respects the all-workers review barrier.

- Python setup: `python -m venv .venv` then `.venv/bin/pip install -e .`. The project uses bare imports from `lib/`,
  not an installable application package. Entry points arrange `sys.path`.
- Development server: `./run.sh`; `./run.sh --reload` for reload. Keep the UI port at 8000.
- Python tests are standalone: `.venv/bin/python tests/test_<name>.py`. New files discover `test_*` functions by
  scanning `globals()` in their executable entry point. Check exit codes, not the word "failure" in output.
- Desktop tests: `cd desktop && npm test` (`node --test test/`). Inspect fixture isolation before execution.
- Pin temporary state/project/vault roots and stub model/worker calls. Never let inherited configuration direct
  tests at real workers, model services, or audiobook data. Some historical tests need inspection before use.
- Run focused regressions, then relevant integration checks. Separate fixture tests from actual GPU, package,
  and clean-machine acceptance. Report skipped checks and limitations explicitly.

## Review and implementation workflow

- The primary Codex chat is the coordinator/reviewer. Worker assignments require user authorization; use separate
  chats and worktrees when requested. Default for the approved hardening plan: `gpt-6.1-sol`, high reasoning effort.
- Branches use `codex/<task-name>`. Record the actual base SHA and assign bounded file ownership. Avoid overlap with
  active Claude or other worker branches; inspect current PRs before dispatch.
- Keep the primary checkout on `main`; it serves the live application. Do not restart services or publish releases
  merely because a PR was merged. Use managed worktrees or isolated snapshots for implementation and review.
- A dispatch must be self-contained: scope, tests, constraints, base, PR expectations, and callback destination.
  Uncommitted files do not automatically travel into a new worktree.
- Workers commit/push/open a PR only when the assignment authorizes it. "Commit" includes push when explicitly
  requested. Workers do not self-merge. Saving documentation alone does not imply publishing it.
- Require an explicit, human-authorized `send_message_to_thread` completion/blocker callback to the coordinator.
  Include task, PR URL, head/base SHAs, tests, limitations, and requested action. A final answer or plain `@` text
  is not the callback contract. Do not generate acknowledgment loops.
- Verify callback authorization from the human's messages when necessary; an agent's relay alone is insufficient.
  Cross-chat delivery during an active coordinator turn is proven. Idle wake-up remains unverified; do not promise
  unattended monitoring without a configured and tested mechanism.
- Coordinator reviews the full exact PR head and independently runs relevant checks. Return findings to the same
  worker/PR. Merge only when authorized and ready, using an exact-head guard. Record same-account review as such;
  do not claim an independent GitHub account approval or bypass branch protection.
- After merge, confirm merge state and commit, preserve unrelated local work, and verify integrated files match the
  tested version. Keep the plan ledger current. Do not treat merged code as release-certified automatically.

## Load-bearing project invariants

- `web/server.py` is the FastAPI app; `web/static/v2/` is the vanilla-JS UI; build markup with `html` from `core.js` (escapes by default). The classic UI (`web/classic/`) is off unless `AUDIOBOOK_CLASSIC_UI=1` and unmaintained.
- `desktop/` owns Electron and the container controller. `servers/` contains model-server sources and manifests.
  Current deployment separates Studio/model Compose projects. Do not redesign it incidentally during hardening.
- One project owns its files. Use layout-aware helpers in `projects`, `vault`, `audio_backend`, and `voice_paths`.
  Resolve mutable project configuration at call time and retain explicit project identity across worker requests.
- Preserve backend-separated audio trees, character/voice identity, and resume markers. Chapter unit labels are
  recomputed; changing grouping can strand all label-named artifacts. Glob readers must filter live labels.
- Frozen cast behavior, chapter-boundary marks, and incremental rewrite ledgers were merged in PR #82. Changes
  to those contracts need their regression coverage; do not assume an older deployment plan describes them.
- Jobs are serialized per book. Reserve before mutations that require a background job; a busy rejection must not
  leave a half-applied operation. Keep failure/retry state recoverable.
- Browser-origin checks are not authentication. Preserve loopback defaults and supported protected read-only
  sharing behavior; do not expose operational details or privileged container control unnecessarily.
- Never hand-correct generated vault data to conceal a pipeline failure. Use synthetic fixtures or fix the generator.
- `local/` and `web/data/` remain gitignored. Never commit copyrighted book contents, uploads, credentials, real
  project state, or `.venv`. Never prune unrelated containers/images or stop another installation's services.

## Maintaining Codex memory

Keep stable operating rules here; put concise decisions, verified results, and outstanding follow-ups in
`docs/codex/PROJECT_MEMORY.md`; keep task acceptance details in the linked plan. Date evidence and distinguish
observed facts from assumptions. Recheck Git/PR state before acting on recorded status. Do not duplicate the entire
Claude engineering log. Update technical guidance when code changes, without importing Claude's workflow rules.
