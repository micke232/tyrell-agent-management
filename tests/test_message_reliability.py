import asyncio
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tyrell.service import Service
from tyrell.state import recover_messages_after_restart


class MessageReliabilityTests(unittest.IsolatedAsyncioTestCase):
    def service(self, directory):
        service = Service(directory, ["unused"])
        service.state.connected = True
        service.state.models = [{"model": "fixture", "isDefault": True}]
        thread = service.state.thread("t")
        thread.update(managed=True, codexStorage="private", name="Agent", status={"type": "idle"},
                      cwd=directory, setupCwd=directory, items=[])
        service.subscribed.add("t")
        return service, thread

    async def test_idle_message_is_persisted_queued_and_exactly_once(self):
        with tempfile.TemporaryDirectory() as directory:
            service, thread = self.service(directory)
            service.send_message = AsyncMock(return_value={"turnId": "turn"})
            request = {"action": "send", "threadId": "t", "text": "work", "clientId": "message-1"}
            first = await service.dispatch(request)
            second = await service.dispatch(request)
            messages = [item for item in thread["items"] if item.get("clientId") == "message-1"]
            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0]["delivery"], "queued")
            self.assertEqual(first["deliveryState"], "queued")
            self.assertTrue(second["duplicate"])
            service.send_message.assert_awaited_once()

    async def test_provider_echo_with_different_item_id_merges_by_client_id(self):
        with tempfile.TemporaryDirectory() as directory:
            service, thread = self.service(directory)
            service.receive_message(thread, "work", "message-echo")
            service.state.event("item/completed", {"threadId": "t", "item": {
                "id": "provider-id", "clientId": "message-echo", "type": "userMessage",
                "content": [{"text": "work"}]}})
            messages = [item for item in thread["items"] if item.get("type") == "userMessage"]
            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0]["delivery"], "received")

    async def test_working_message_is_immediately_steering_received_then_steered(self):
        with tempfile.TemporaryDirectory() as directory:
            service, thread = self.service(directory)
            thread.update(status={"type": "active"}, turnId="turn")
            seen = []
            async def send(*args):
                seen.append(thread["items"][-1]["delivery"])
                return {"turnId": "turn"}
            service.send_message = send
            result = await service.dispatch({"action": "send", "threadId": "t", "text": "more", "clientId": "steer-1"})
            self.assertEqual(seen, ["steeringReceived"])
            self.assertEqual(result["deliveryState"], "steered")
            self.assertEqual(thread["items"][-1]["delivery"], "steered")

    async def test_provider_disconnect_retains_message_and_adds_one_system_response(self):
        with tempfile.TemporaryDirectory() as directory:
            service, thread = self.service(directory)
            service.send_message = AsyncMock(side_effect=RuntimeError("disconnect"))
            request = {"action": "send", "threadId": "t", "text": "work", "clientId": "failed-1"}
            with self.assertRaises(RuntimeError):
                await service.dispatch(request)
            self.assertEqual(thread["items"][0]["delivery"], "retryable")
            self.assertIn("failed-1", thread["items"][1]["text"])
            duplicate = await service.dispatch(request)
            self.assertTrue(duplicate["duplicate"])
            self.assertEqual(len([item for item in thread["items"] if item["type"] == "appNotice"]), 1)

    async def test_mcp_timeout_retains_message_without_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            service, thread = self.service(directory)
            thread.update(status={"type": "active"}, turnId="turn")
            service.receive_message(thread, "work", "mcp-1")
            service.message_delivery(thread, "mcp-1", "queued")
            service.rpc = SimpleNamespace(call=AsyncMock(return_value={}))
            service.state.data["settings"]["providerToolTimeout"] = 300
            service.tool_started[("t", "tool")] = 0
            with patch("tyrell.service.time", wraps=time) as clock:
                clock.monotonic.return_value = 300
                await service.check_codex_tools()
                self.assertEqual(thread["items"][0]["delivery"], "queued")
                service.rpc.call.assert_not_awaited()

                clock.monotonic.return_value = 301
                await service.check_codex_tools()
            self.assertEqual(thread["items"][0]["delivery"], "retryable")
            self.assertIn("timed out", thread["items"][1]["text"])
            service.rpc.call.assert_awaited_once()

    async def test_service_restart_marks_unconfirmed_message_retryable(self):
        with tempfile.TemporaryDirectory() as directory:
            service, thread = self.service(directory)
            service.receive_message(thread, "work", "restart-1")
            recover_messages_after_restart(thread)
            service.state.save()
            restored = Service(directory, ["unused"]).state.thread("t")
            self.assertEqual(restored["items"][0]["delivery"], "retryable")
            self.assertEqual(len([item for item in restored["items"] if item["type"] == "appNotice"]), 1)

    async def test_are_you_there_answers_normally_without_provider_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            service, thread = self.service(directory)
            service.send_message = AsyncMock()
            result = await service.dispatch({"action": "send", "threadId": "t", "text": "Är du där?", "clientId": "hello-1"})
            self.assertFalse(result["startedTurn"])
            self.assertEqual(thread["items"][0]["delivery"], "answered")
            self.assertIn("Jag är här", thread["items"][1]["text"])
            service.send_message.assert_not_awaited()

    async def test_startup_and_runtime_reconcile_multiple_agents_and_persist_audit(self):
        with tempfile.TemporaryDirectory() as directory:
            service, thread = self.service(directory)
            thread.update(agentConfig={"model": "gpt-5.6-sol"}, nextModel="gpt-5.6-sol")
            other = service.state.thread("copilot-two")
            other.update(managed=True, provider="copilot", agentConfig={"model": "claude-opus-5"})
            service.state.save()
            service = Service(directory, ["unused"])
            service.state.models = [{"model": "gpt-6.2-sol", "isDefault": True}]
            service.copilot.status["models"] = [{"id": "auto", "name": "Auto"}]
            service.reconcile_catalogs()
            service.reconcile_catalogs()
            restored = Service(directory, ["unused"]).state
            thread = restored.thread("t")
            self.assertEqual(thread["nextModel"], "gpt-6.2-sol")
            self.assertEqual(thread["agentConfig"]["model"], thread["nextModel"])
            self.assertEqual(thread["modelHistory"][0]["oldModel"], "gpt-5.6-sol")
            self.assertEqual(len(thread["modelHistory"]), 1)
            self.assertEqual(restored.thread("copilot-two")["nextModel"], "auto")
            service.state.models = [{"model": "new-default", "isDefault": True}]
            service.reconcile_catalogs("codex")
            self.assertEqual(service.state.thread("t")["nextModel"], "new-default")

    async def test_missing_catalog_survives_restart_then_sends_once_with_migrated_model(self):
        with tempfile.TemporaryDirectory() as directory:
            service, thread = self.service(directory)
            thread["agentConfig"] = {"model": "gpt-5.6-terra"}
            service.state.models = []
            request = {"action": "send", "threadId": "t", "text": "svara", "clientId": "catalog-1"}
            result = await service.dispatch(request)
            self.assertEqual(result["deliveryState"], "waitingCatalog")
            self.assertNotIn("modelHistory", thread)
            service = Service(directory, ["unused"])
            service.state.connected = True
            service.subscribed.add("t")
            service.state.models = [{"model": "gpt-6.1-terra"}]
            service.refresh_skills = AsyncMock(return_value=[])
            service.rpc = SimpleNamespace(call=AsyncMock(return_value={"turn": {"id": "turn", "status": "inProgress"}}))
            await service.drain_catalog_queue()
            await service.drain_catalog_queue()
            self.assertTrue((await service.dispatch(request))["duplicate"])
            service.rpc.call.assert_awaited_once()
            method, params = service.rpc.call.await_args.args
            self.assertEqual((method, params["model"], params["clientUserMessageId"]),
                             ("turn/start", "gpt-6.1-terra", "catalog-1"))

    async def test_user_echo_is_not_provider_progress_and_orphan_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as directory:
            service, thread = self.service(directory)
            service.receive_message(thread, "svara", "silent-1")
            thread.update(status={"type": "active"}, turnId="turn",
                firstProviderWatch={"turnId": "turn", "startedAt": time.time() - 70,
                    "deadline": time.time() - 10, "clientIds": ["silent-1"]})
            service.state.save()
            service = Service(directory, ["unused"])
            service.state.connected = True
            thread = service.state.thread("t")
            service.rpc = SimpleNamespace(call=AsyncMock(return_value={}))
            service.codex_event("item/completed", {"threadId": "t", "turnId": "turn", "item": {
                "type": "userMessage", "id": "echo", "clientId": "silent-1", "text": "svara"}})
            self.assertNotIn("providerActivityAt", thread)
            await service.check_first_provider_event()
            await service.check_first_provider_event()
            service.rpc.call.assert_awaited_once_with("turn/interrupt", {"threadId": "t", "turnId": "turn"}, timeout=5)
            self.assertEqual(thread["items"][0]["delivery"], "retryable")
            self.assertEqual(len([item for item in thread["items"] if item.get("id") == "message-status-silent-1"]), 1)
