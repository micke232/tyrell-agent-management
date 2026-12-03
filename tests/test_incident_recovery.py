import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tyrell.connections import CopilotProbe, connection_badges
from tyrell.owned_processes import table
from tyrell.rpc import ProviderUnavailableBeforeSend, Rpc
from tyrell.service import Service
from tyrell.state import State


COPILOT = r"""
import json, sys
def send(value):
    payload = json.dumps(value).encode()
    sys.stdout.buffer.write(("Content-Length: %d\r\n\r\n" % len(payload)).encode() + payload)
    sys.stdout.buffer.flush()
def event(session, kind, data=None):
    send({"method": "session.event", "params": {"sessionId": session,
          "event": {"type": kind, "data": data or {}}}})
while header := sys.stdin.buffer.readline():
    sys.stdin.buffer.readline()
    request = json.loads(sys.stdin.buffer.read(int(header.split(b":", 1)[1])))
    if "id" not in request:
        continue
    method, params = request["method"], request["params"]
    session = params.get("sessionId")
    if method == "session.send" and params["displayPrompt"] == "disconnect":
        break
    result = {"ping": {"protocolVersion": 3},
              "auth.getStatus": {"isAuthenticated": True, "host": "https://github.com"},
              "models.list": {"models": [{"id": "test"}]}}.get(method, {"sessionId": session})
    send({"id": request["id"], "result": result})
    if method == "session.send":
        if params["displayPrompt"] != "empty":
            event(session, "assistant.message", {"messageId": params["displayPrompt"], "content": "OK"})
        event(session, "session.idle")
"""


class IncidentRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def until(self, condition, timeout=4):
        async def poll():
            while not condition():
                await asyncio.sleep(.01)
        await asyncio.wait_for(poll(), timeout)

    async def test_copilot_transport_reused_for_sequential_turns_and_replaced_after_disconnect(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(directory, ["unused"])
            runtime = service.copilot_runtime
            thread = service.state.thread("copilot-stress")
            thread.update(provider="copilot", managed=True, cwd=directory)
            runtime.request_changes = lambda _: None

            async def start(probe, executable, cwd, host=None):
                probe.process = await asyncio.create_subprocess_exec(
                    sys.executable, "-u", "-c", COPILOT, cwd=cwd,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, start_new_session=True)
                await probe.owner.register(probe.process)

            with patch.object(CopilotProbe, "start", start), patch("tyrell.copilot_runtime.copilot_executable", return_value="fixture"):
                try:
                    await asyncio.gather(*(runtime.ensure() for _ in range(8)))
                    first = runtime.process.pid
                    config = {"model": "test", "copilotAccess": "Ask"}
                    for turn in range(12):
                        await runtime.message(thread, f"turn-{turn}", config, {}, f"request-{turn}")
                        await self.until(lambda: thread.get("lastTurnStatus") == "completed")
                        self.assertEqual(runtime.process.pid, first)
                        self.assertEqual(set(service.owned_processes.groups), {str(first)})
                    await runtime.message(thread, "empty", config, {}, "empty-receipt")
                    await self.until(lambda: thread.get("lastTurnStatus") == "failed")
                    self.assertTrue(any(item.get("clientId") == "empty-receipt" and item["delivery"] == "retryable"
                                        for item in thread["items"]))
                    with self.assertRaisesRegex(RuntimeError, "disconnected"):
                        await runtime.message(thread, "disconnect", config, {}, "disconnected")
                    await self.until(lambda: not runtime.healthy)
                    self.assertFalse(service.providers()["copilot"]["connected"])
                    self.assertTrue(any(item.get("clientId") == "disconnected" and item["delivery"] == "retryable"
                                        for item in thread["items"]))
                    await runtime.message(thread, "after-disconnect", config, {}, "last")
                    await self.until(lambda: thread.get("lastTurnStatus") == "completed")
                    self.assertNotEqual(first, runtime.process.pid)
                    self.assertNotIn(first, await table())
                    self.assertEqual(set(service.owned_processes.groups), {str(runtime.process.pid)})
                finally:
                    await runtime.reset()
                self.assertFalse(service.owned_processes.groups)

    async def test_sequential_codex_turns_keep_one_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            command = [sys.executable, "-B", str(Path(__file__).with_name("fake_codex.py"))]
            service = Service(directory, command)
            rpc = service.rpc = Rpc(command, service.codex_event, service.on_request, owner=service.owned_processes)
            await rpc.connect()
            service.copilot_runtime.request_changes = lambda _: None
            self.addAsyncCleanup(rpc.close)
            service.state.connected = True
            service.state.models = await service.pages("model/list", {})
            thread = service.state.merge_thread((await rpc.call("thread/start", {"cwd": directory}))["thread"])
            thread["managed"] = True
            service.subscribed.add(thread["id"])
            service.refresh_skills = AsyncMock(return_value=[])
            pid = rpc.process.pid
            for turn in range(5):
                request = {"action": "send", "threadId": thread["id"], "text": "Reply OK", "clientId": str(turn)}
                await service.dispatch(request)
                await self.until(lambda: thread.get("lastTurnStatus") == "completed")
                self.assertTrue((await service.dispatch(request))["duplicate"])
                self.assertEqual(set(service.owned_processes.groups), {str(pid)})
            self.assertTrue(service.providers()["codex"]["runtimeHealthy"])
            await rpc.close()
            self.assertFalse(service.providers()["codex"]["connected"])

    async def test_catalog_wait_expires_across_service_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(directory, ["unused"])
            thread = service.state.thread("fixture")
            thread["managed"] = True
            request = {"action": "send", "threadId": "fixture", "text": "Fix the issue", "clientId": "wait"}
            self.assertEqual((await service.dispatch(request))["deliveryState"], "waitingCatalog")
            thread["items"][0]["receivedAt"] = time.time() - 150
            service.state.save()
            service = Service(directory, ["unused"])
            await service.drain_catalog_queue()
            await service.drain_catalog_queue()
            items = State(directory).thread("fixture")["items"]
            self.assertEqual(items[0]["delivery"], "retryable")
            self.assertEqual(len([item for item in items if item["type"] == "appNotice"]), 1)

    def test_signed_in_but_dead_runtime_is_not_green(self):
        data = {"providers": {"copilot": {"status": "connected", "authenticated": True, "runtimeHealthy": False}}}
        self.assertIn(("○ Copilot Runtime offline", "warning"), connection_badges(data, 120))

    async def test_safe_preflight_retries_once_but_uncertain_send_does_not(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(directory, ["unused"])
            service.state.connected = True
            service.state.models = [{"model": "fixture"}]
            thread = service.state.thread("fixture")
            thread["managed"] = True
            service.send_message = AsyncMock(side_effect=[
                ProviderUnavailableBeforeSend("not sent"), RuntimeError("delivery uncertain")])
            request = {"action": "send", "threadId": "fixture", "text": "Fix the issue", "clientId": "retry"}
            self.assertEqual((await service.dispatch(request))["deliveryState"], "waitingCatalog")
            await service.drain_catalog_queue()
            await service.drain_catalog_queue()
            self.assertEqual(service.send_message.await_count, 2)
            self.assertEqual(thread["items"][0]["delivery"], "retryable")

    async def test_explicit_work_plan_continues_once(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(directory, ["unused"])
            service.state.connected = True
            service.state.models = [{"model": "fixture"}]
            thread = service.state.thread("fixture")
            thread["managed"] = True
            service.receive_message(thread, "Fix the issue", "original")

            def plan_only(turn):
                service.state.event("turn/started", {"threadId": "fixture", "turn": {"id": turn}})
                service.state.event("item/completed", {"threadId": "fixture", "item": {
                    "id": "plan-" + turn, "type": "agentMessage", "text": "Plan:\n- [ ] Fix the issue"}})
                service.state.event("turn/completed", {"threadId": "fixture", "turn": {
                    "id": turn, "status": "completed"}})

            plan_only("first")
            self.assertIn("planContinuation", thread)

            async def send(*args):
                plan_only("second")
                return {}

            service.send_message = AsyncMock(side_effect=send)
            await service.drain_catalog_queue()
            await service.drain_catalog_queue()
            service.send_message.assert_awaited_once()
            self.assertNotIn("planContinuation", thread)
