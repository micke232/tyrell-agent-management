import asyncio
import curses
import json
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_presentation import Screen
from tyrell.owned_processes import OwnedProcesses
from tyrell.progress import agent_conversation_text, plan_match
from tyrell.rpc import Rpc
from tyrell.service import Service
from tyrell.ui import Dashboard


class PerformanceBudgets(unittest.IsolatedAsyncioTestCase):
    async def test_idle_snapshot_skips_encoding_and_in_place_updates_invalidate(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(directory, ["unused"])
            thread = service.state.thread("history")
            thread.update(managed=True, cwd=directory, items=[
                {"id": str(i), "type": "agentMessage", "text": "Result " * 120} for i in range(120)])
            req = {"action": "snapshot", "conditional": True, "view": "chat", "threadId": "history"}
            frame = service.snapshot_frame(req, await service.dispatch(req))
            req["snapshotVersion"] = json.loads(frame)["result"]["snapshotVersion"]
            original = json.dumps
            with patch("tyrell.service.json.dumps", wraps=original) as encode:
                for _ in range(20):
                    unchanged = service.snapshot_frame(req, await service.dispatch(req))
                    self.assertLess(len(unchanged), 64)
                    self.assertTrue(json.loads(unchanged)["result"]["notModified"])
                encode.assert_not_called()
                thread["items"][-1]["text"] += " latest"
                changed = json.loads(service.snapshot_frame(req, await service.dispatch(req)))["result"]
                encode.assert_called_once()
            self.assertTrue(changed["threads"]["history"]["items"][-1]["text"].endswith(" latest"))
            self.assertNotEqual(req["snapshotVersion"], changed["snapshotVersion"])

    def test_idle_poll_delivers_only_changed_snapshot(self):
        ui = Dashboard("/tmp")
        responses = iter([{"snapshotVersion": "start", "threads": {}}, *[{"notModified": True}] * 20])
        calls = []

        def request(*args, **kwargs):
            calls.append(kwargs["snapshotVersion"])
            value = next(responses)
            if len(calls) == 21:
                ui.stopped.set()
            return value

        with patch("tyrell.ui.request", side_effect=request), patch.object(ui.refresh_requested, "wait"):
            ui.polling()
        self.assertEqual(calls, [None] + ["start"] * 20)
        self.assertEqual(ui.updates.qsize(), 1)

    async def test_idle_catalog_and_process_inventory_do_not_write_state(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(directory, ["unused"])
            info = {"id": "t", "name": "Agent", "status": {"type": "idle"}}
            service.state.merge_thread(info)
            service.state.dirty = False
            service.state.merge_thread(info)
            self.assertFalse(service.state.dirty)
            service.state.merge_thread({**info, "name": "Renamed"})
            self.assertTrue(service.state.dirty)

            registry = OwnedProcesses(directory)
            leader = {"group": 123, "birth": "leader"}
            registry.groups["123"] = {"123": leader}
            table = AsyncMock(return_value={123: leader})
            with patch("tyrell.owned_processes.table", table), patch.object(registry, "save") as save:
                await registry.refresh()
                save.assert_not_called()
                table.return_value[456] = {"group": 123, "birth": "child"}
                await registry.refresh()
                save.assert_called_once()
            self.assertIn("456", registry.groups["123"])

    def test_typing_does_not_reparse_large_unchanged_history(self):
        items = [{"id": str(i), "type": "agentMessage", "text": "**Result** " + str(i)} for i in range(180)]
        ui = Dashboard("/tmp", {"threads": {"a": {"id": "a", "items": items, "status": {"type": "idle"}}}, "tasks": []})
        ui.update()
        ui.focus = "chat"
        agent_conversation_text.cache_clear()
        with patch("curses.curs_set"), patch("tyrell.progress.plan_match", wraps=plan_match) as parse:
            ui.render(Screen(40, 120))
            self.assertEqual(parse.call_count, len(items))
            for key in "fast typing":
                ui.input_key(key)
                ui.render(Screen(40, 120))
            self.assertEqual(parse.call_count, len(items))
            items[-1]["text"] += " new"
            ui.render(Screen(40, 120))
            self.assertEqual(parse.call_count, len(items) + 1)

    def test_hover_flood_does_not_require_render_or_command_search(self):
        ui = Dashboard("/tmp")
        stream = list("\x1b[<35;12;20M" * 100)

        def next_key():
            if stream:
                return stream.pop(0)
            raise curses.error()

        screen = Mock(get_wch=Mock(side_effect=next_key))
        with patch("tyrell.ui.time.monotonic", return_value=0), patch.object(ui, "update_pointer") as pointer:
            with patch.object(ui, "command_options") as commands:
                self.assertFalse(ui.input_burst(screen, next_key()))
        pointer.assert_called_once_with(11, 19)
        commands.assert_not_called()
        self.assertFalse(stream)

    async def test_provider_burst_preserves_text_and_flushes_before_completion(self):
        observed = []
        transport = Rpc(["unused"], lambda method, params: observed.append((method, params)), lambda _: None)
        reader = asyncio.StreamReader()
        transport.process = Mock(stdout=reader)
        delta = "item/agentMessage/delta"
        for i in range(200):
            value = {"method": delta, "params": {"threadId": "t", "turnId": "a", "itemId": "i", "delta": str(i) + " "}}
            reader.feed_data((json.dumps(value) + "\n").encode())
        reader.feed_data(b'{"method":"turn/completed","params":{"threadId":"t","turn":{"id":"a","status":"completed"}}}\n')
        reader.feed_eof()
        await transport.read()
        self.assertEqual(observed[-1][0], "turn/completed")
        self.assertEqual("".join(params["delta"] for method, params in observed[:-1]), "".join(f"{i} " for i in range(200)))
        self.assertLessEqual(len(observed), 5)

    async def test_files_burst_uses_one_debounce_and_one_followup_for_mid_scan_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Service(directory, ["unused"]).copilot_runtime
            sleeping, wake, scanning, finish = (asyncio.Event() for _ in range(4))

            async def delay(_):
                sleeping.set()
                await wake.wait()

            async def scan(_):
                scanning.set()
                await finish.wait()

            mock_scan = AsyncMock(side_effect=scan)
            with patch("tyrell.provider_runtime.asyncio.sleep", side_effect=delay), patch.object(runtime, "collect_changes", mock_scan):
                runtime.request_changes("fixture")
                await sleeping.wait()
                for _ in range(200):
                    runtime.request_changes("fixture")
                wake.set()
                await scanning.wait()
                mock_scan.assert_awaited_once()
                for _ in range(200):
                    runtime.request_changes("fixture")
                finish.set()
                await runtime.diff_jobs["fixture"]
                self.assertEqual(mock_scan.await_count, 2)
