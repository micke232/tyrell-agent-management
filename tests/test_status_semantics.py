import json
import tempfile
import unittest
from pathlib import Path

from tyrell.message_intent import quick_reply
from tyrell.service import Service
from tyrell.state import status_explanation, status_label


class StatusSemanticsTests(unittest.IsolatedAsyncioTestCase):
    def thread(self, plan, turn="completed"):
        return {"id": "t", "status": {"type": "idle"}, "lastTurnStatus": turn,
                "activity": turn, "items": [], "plan": plan}

    def test_completed_turn_with_incomplete_plan_is_ready_but_task_incomplete(self):
        thread = self.thread([{"step": "one", "status": "completed"}, {"step": "two", "status": "inProgress"}])
        self.assertEqual(status_label(thread), "idle")
        self.assertEqual(status_explanation(thread), "Task incomplete · Plan 1/2 · Last turn completed")
        reply = quick_reply("Är du klar?", thread)
        self.assertIn("Task incomplete · Plan 1/2", reply)
        self.assertNotIn("Status: idle", reply)

    async def test_idle_agent_exposes_waiting_and_running_background_update(self):
        with tempfile.TemporaryDirectory() as raw:
            service = Service(raw, ["unused"])
            Path(raw, "background-jobs.json").write_text(json.dumps([
                {"id": "update", "type": "update", "status": "waiting", "phase": "Waiting for agents", "secret": "hidden"}]))
            snapshot = await service.dispatch({"action": "snapshot"})
            self.assertEqual(snapshot["backgroundJobs"][0]["status"], "waiting")
            self.assertNotIn("secret", snapshot["backgroundJobs"][0])
            thread = self.thread([]); thread["backgroundJobs"] = snapshot["backgroundJobs"]
            self.assertEqual(status_explanation(thread, snapshot["backgroundJobs"]), "Background update waiting · Waiting for agents")
            live = service.state.thread("t"); live.update(thread, managed=True, codexStorage="private")
            reply = await service.dispatch({"action": "send", "threadId": "t", "text": "Hur går det?"})
            self.assertIn("Background update waiting · Waiting for agents", reply["reply"])
            self.assertFalse(reply["startedTurn"])
            snapshot["backgroundJobs"][0].update(status="running", phase="Installing verified wheel")
            self.assertEqual(status_explanation(thread, snapshot["backgroundJobs"]), "Background update running · Installing verified wheel")

    def test_verified_complete_task_is_distinct_from_completed_turn(self):
        thread = self.thread([{"step": "one", "status": "completed"}, {"step": "two", "status": "completed"}])
        self.assertEqual(status_explanation(thread), "Task complete · Plan 2/2 · Last turn completed")

    def test_failed_and_rolled_back_background_update_are_explicit(self):
        thread = self.thread([])
        failed = [{"status": "failed", "phase": "Service verification failed"}]
        rolled = [{"status": "rolledBack", "phase": "Previous installation restored"}]
        self.assertEqual(status_explanation(thread, failed), "Background update failed · Service verification failed")
        self.assertEqual(status_explanation(thread, rolled), "Background update rollback verified · Previous installation restored")
