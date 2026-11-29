import subprocess
import tempfile
import unittest
from pathlib import Path

from tyrell.checkout_delivery import deliver, is_delivery_instruction, is_worktree_instruction
from tyrell.service import Service
from tyrell.worktrees import create_worktree


def git(cwd, *args):
    result = subprocess.run(("git", "-C", str(cwd), *args), capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


class WorkspaceHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"; self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "tracked").write_text("base")
        git(self.repo, "add", "."); git(self.repo, "commit", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")

    async def test_intents_and_bidirectional_binary_transfer_without_git_mutation(self):
        self.assertTrue(is_delivery_instruction("Flytta till min vanliga checkout och fortsätt där"))
        self.assertTrue(is_worktree_instruction("Flytta arbetet till en isolerad worktree"))
        worktree = await create_worktree(self.repo, self.root / "worktrees", "one", "agent", self.base, detached=True)
        source = Path(worktree["cwd"])
        (source / "tracked").write_text("changed")
        (source / "binary").write_bytes(b"a\0b")
        head = git(self.repo, "rev-parse", "HEAD")
        deliver(worktree, self.root / "backups")
        self.assertEqual((self.repo / "tracked").read_text(), "changed")
        self.assertEqual((self.repo / "binary").read_bytes(), b"a\0b")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        second = await create_worktree(self.repo, self.root / "worktrees", "two", "agent", head, detached=True)
        deliver({"cwd": str(self.repo), "repo": str(self.repo), "destination": second["cwd"],
                 "baseCommit": head, "allowDetached": True}, self.root / "backups")
        self.assertEqual((Path(second["cwd"]) / "tracked").read_text(), "changed")

    async def test_conflict_leaves_destination_untouched(self):
        worktree = await create_worktree(self.repo, self.root / "worktrees", "one", "agent", self.base, detached=True)
        (Path(worktree["cwd"]) / "tracked").write_text("agent")
        (self.repo / "tracked").write_text("owner")
        with self.assertRaisesRegex(ValueError, "conflicting"):
            deliver(worktree, self.root / "backups")
        self.assertEqual((self.repo / "tracked").read_text(), "owner")

    async def test_prompt_moves_same_thread_and_preserves_history_and_plan(self):
        worktree = await create_worktree(self.repo, self.root / "worktrees", "one", "agent", self.base, detached=True)
        (Path(worktree["cwd"]) / "tracked").write_text("agent")
        service = Service(self.root / "state", ["unused"])
        service.state.connected = True
        thread = service.state.thread("thread")
        thread.update(name="Agent", managed=True, codexStorage="private", status={"type": "idle"}, cwd=worktree["cwd"], setupCwd=worktree["cwd"],
                      projectRoot=str(self.repo), agentWorktree=worktree,
                      plan=[{"step": "Keep", "status": "inProgress"}],
                      items=[{"id": "old", "type": "agentMessage", "text": "history"}])
        result = await service.dispatch({"action": "send", "threadId": "thread",
                                         "text": "Flytta till min vanliga checkout och fortsätt där", "clientId": "client"})
        self.assertEqual(Path(result["cwd"]), self.repo.resolve())
        self.assertEqual(thread["plan"][0]["step"], "Keep")
        self.assertEqual(thread["items"][0]["text"], "history")
        self.assertNotIn("agentWorktree", thread)
        self.assertEqual((self.repo / "tracked").read_text(), "agent")
