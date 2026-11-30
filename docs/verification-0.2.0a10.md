# Workspace and provider stability — 0.2.0a10

This local update completes the November workspace/stability request. No commit,
push, merge, reset or branch checkout is performed by workspace moves.

## Acceptance coverage

| Requirement | Implementation and evidence |
| --- | --- |
| Current checkout default; optional worktree | `useWorktree=False`; CLI `start --local` / `--worktree`; task workspace metadata survives subsequent messages. Acceptance test covers both choices. |
| Same feature in prompt, UI and CLI | `WorkspaceMoves.move_workspace` handles chat commands, Setup's move action and `tyrell workspace THREAD local\|worktree\|repo [PATH]`. CLI test uses a real local service socket. |
| Same conversation across checkout, worktree and repository | Sticky provider cwd is updated with `thread/settings/update`; each next turn explicitly replaces `runtimeWorkspaceRoots`. Copilot detaches/resumes its same session ID. Repository switches keep the former repository's files in place; they never copy unrelated project files. |
| Staged, unstaged, untracked and binary changes | File hashes, atomic file replacement and a temporary Git index preserve staged/unstaged separation. A roundtrip may reuse its recorded previous baseline only if it remains unchanged. |
| Conflict and writer protection | Dirty destinations, mismatching HEADs/repositories, symlink parents, conflicting files, active provider turns, pending requests and other checkout owners block transfer. Workspace moves are serialized. |
| Backup and rollback | Private manifests and index/file backups precede writes. Provider failure restores files, index and metadata. A persisted journal blocks sends after uncertain recovery; reconnect retries recovery. Unknown external edits are preserved and require review rather than being overwritten by rollback. |
| History, plan, name and Files | Moves preserve identity, history and plan; Files refreshes from the destination HEAD. Local notices survive provider history reload. Ordinary later turns may publish a new plan. |
| Copilot orphan detection | Watchdog runs every five seconds, independent of new events. Missing runtime/session and uncertain delivery are reconciled without replaying prompts. |
| MCP/tool timeout and cancellation | RPC deadlines include blocked writes; cancellation notification is bounded. Codex tool timeout interrupts the owning turn; Copilot uses session abort. An unresponsive owned runtime is closed and affected turns interrupted. Pending user approvals are exempt. Default tool deadline is 300 seconds (`providerToolTimeout` in settings); quiet Copilot turns are checked after 600 seconds. |
| Simple chat does not resume old work | Greetings and simple status questions are answered by Tyrell without a model turn. Every provider message also receives a current-message-only instruction; arbitrary language understanding remains model-dependent. |
| Message acknowledgements | Sending, queued, accepted, steering accepted and unconfirmed are distinguished. Local echoes are not represented as proof of a model read receipt; provider protocols do not expose that guarantee. |
| Live tool activity | Partial tool output updates activity and timestamps, with terminal tool statuses reconciled at turn completion. |
| Duplicate/orphan process cleanup | Only Tyrell-created process groups are recorded. Birth signatures reject PID reuse; recorded provider/MCP children are cleaned on close and after restart. Unowned processes are never killed by matching their names. |
| Failure/interrupt plan state | Unfinished active steps return to pending, retain the turn outcome, and are never falsely marked done. Pending requests and active tool statuses are reconciled. |
| Safe local deployment | `scripts/update_runtime.py` uses explicit Codex/Node/runtime paths, checks all visible/hidden agents, backs up runtime/state, waits for shutdown, verifies providers and installed bytes, and propagates rollback failures. No launchd retry jobs. |

## Verification

- Full regression suite: 196 tests passed (Python 3.9).
- Workspace acceptance tests cover file/index roundtrip, real subprocess RPC,
  live service CLI, conflicts, concurrent writers, rollback/recovery, default
  workspace choice, no-work chat and symlink containment.
- Ownership tests use real child processes and an unrelated process, plus a
  simulated reused PID.
- `scripts/check_workspace_live.py` uses the real installed Codex executable,
  temporary Git repositories and isolated provider storage. Three actual model
  turns preserve a memory marker in the same thread and verify cwd in both
  directions, with staged/unstaged changes and a binary file. It does not change
  any existing user agent or repository. Use `--installed` from outside the
  checkout to verify the installed wheel.
- `git diff --check` and Python compilation pass.

## Deliberate boundaries

Cross-repository switching preserves old work where it is; transferring files
between unrelated repositories is rejected. Workspace moves are supported for
Codex and Copilot; unsupported OpenCode moves fail explicitly. Model read
receipts are not fabricated. Recovery refuses to overwrite externally changed
files and retains its backup. Historical unowned processes cannot safely be
classified as duplicates and are left alone.

## Installed verification — 2026-11-30

Installed 0.2.0a10 with the one-shot updater. Codex and Copilot reconnected;
no background errors were reported. All 22 persisted agent records remain.
The terminal dashboard rendered and exited normally. The live same-thread,
three-turn workspace test also passed against the installed package from
outside the source checkout. No Tyrell launchd update jobs remain.
Runtime/state backup: `~/.codex-dashboard/update-backup-26j3hkpy`.
Verification logs are retained under `.runtime/verification-a10/`.
