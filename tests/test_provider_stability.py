import tempfile
import unittest
from unittest.mock import AsyncMock

from tyrell.copilot_runtime import CopilotRequestUncertain, CopilotRuntime
from tyrell.rpc import Rpc, RpcError
from tyrell.state import State


class ProviderStabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_rpc_timeout_sends_protocol_cancel(self):
        rpc = Rpc(["unused"], lambda *_: None, lambda *_: None)
        rpc.send = AsyncMock()
        with self.assertRaisesRegex(RpcError, "timed out"):
            await rpc.call("mcp/call", {}, timeout=.01)
        self.assertEqual(rpc.send.await_args_list[-1].args[0]["method"], "$/cancelRequest")

    async def test_copilot_timeout_sends_cancel_and_orphan_turn_is_interrupted(self):
        with tempfile.TemporaryDirectory() as directory:
            state = State(directory)
            runtime = CopilotRuntime(state, directory, lambda: None, lambda _: None)
            runtime.send = AsyncMock()
            with self.assertRaises(CopilotRequestUncertain):
                await runtime.call("session.send", {}, timeout=.01)
            self.assertEqual(runtime.send.await_args_list[-1].args[0]["method"], "$/cancelRequest")
            thread = state.thread("copilot-orphan")
            thread.update(status={"type": "active", "activeFlags": []}, turnId="turn", name="Orphan",
                          items=[{"id":"message","clientId":"orphan-message","type":"userMessage","text":"work","delivery":"queued"}])
            await runtime.incoming({"method": "session.event", "params": {"sessionId": "orphan", "event": {"type": "session.idle"}}})
            self.assertEqual(thread["lastTurnStatus"], "interrupted")
            self.assertIn("Orphaned", thread["activity"])
            self.assertEqual(thread["items"][0]["delivery"], "retryable")
            self.assertIn("orphan-message", thread["items"][1]["text"])

    async def test_partial_tool_output_updates_activity(self):
        with tempfile.TemporaryDirectory() as directory:
            state = State(directory)
            runtime = CopilotRuntime(state, directory, lambda: None, lambda _: None)
            runtime.sessions["copilot-session"] = (directory, "")
            runtime.event("copilot-session", {"type": "tool.execution_start", "data": {
                "toolCallId": "tool", "toolName": "search", "arguments": {}}})
            runtime.event("copilot-session", {"type": "tool.execution_partial_result", "data": {
                "toolCallId": "tool", "toolName": "search", "partialOutput": "working"}})
            self.assertEqual(state.thread("copilot-session")["activity"], "search · streaming output")

    async def test_orphan_is_recovered_without_any_event_or_turn_id(self):
        with tempfile.TemporaryDirectory() as directory:
            state = State(directory)
            runtime = CopilotRuntime(state, directory, lambda: None, lambda _: None)
            thread = state.thread('copilot-orphan')
            thread.update(status={'type':'active'}, plan=[{'step':'work','status':'inProgress'}])
            runtime.request_changes = lambda _: None
            await runtime.check_health()
            self.assertEqual(thread['lastTurnStatus'], 'interrupted')
            self.assertEqual(thread['plan'][0]['status'], 'pending')
            self.assertFalse(state.requests)

    async def test_tool_timeout_aborts_once_and_does_not_replay(self):
        import time
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            state = State(directory)
            runtime = CopilotRuntime(state, directory, lambda: None, lambda _: None)
            t = state.thread('copilot-t')
            t.update(status={'type':'active'}, turnId='turn', provider='copilot')
            runtime.process = SimpleNamespace(returncode=None)
            runtime.sessions[t['id']] = (directory, '')
            runtime.tools[(t['id'],'tool')] = {'startedAt':time.time()-500, 'name':'mcp/tool'}
            runtime.call = AsyncMock(return_value={})
            runtime.request_changes = lambda _: None
            await runtime.check_health(); await runtime.check_health()
            self.assertEqual(runtime.call.await_count, 1)
            self.assertEqual(runtime.call.await_args.args[0], 'session.abort')
            self.assertEqual(t['lastTurnStatus'], 'interrupted')
            self.assertFalse(runtime.tools)

            # A later turn must not inherit the previous turn's expired tool.
            t.update(status={'type':'active'}, turnId='next-turn', startedAt=time.time(),
                     lastProviderEvent=time.time())
            await runtime.check_health()
            self.assertEqual(runtime.call.await_count, 1)
            self.assertEqual(t['status']['type'], 'active')

    async def test_slow_transport_send_is_bounded_and_cancel_is_bounded(self):
        import asyncio
        async def stuck(*args): await asyncio.sleep(60)
        rpc = Rpc(['unused'], lambda *_: None, lambda *_: None)
        rpc.send = stuck
        with self.assertRaises(RpcError):
            await asyncio.wait_for(rpc.call('mcp/call', {}, timeout=.01), 2)
        self.assertFalse(rpc.pending)

    async def test_task_cancellation_cleans_pending_request(self):
        import asyncio
        rpc = Rpc(['unused'], lambda *_: None, lambda *_: None)
        rpc.send = AsyncMock()
        task = asyncio.create_task(rpc.call('mcp/call', {}, timeout=10))
        await asyncio.sleep(.01); task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertFalse(rpc.pending)
        self.assertEqual(rpc.send.await_args.args[0]['method'], '$/cancelRequest')

    async def test_codex_mcp_timeout_uses_turn_interrupt(self):
        import time
        from types import SimpleNamespace
        from tyrell.service import Service
        with tempfile.TemporaryDirectory() as directory:
            service = Service(directory, ['unused'])
            thread = service.state.thread('t')
            thread.update(managed=True, status={'type':'active'}, turnId='turn')
            service.rpc = SimpleNamespace(call=AsyncMock(return_value={}))
            service.tool_started[('t','mcp')] = time.monotonic()-500
            await service.check_codex_tools()
            service.rpc.call.assert_awaited_once_with('turn/interrupt', {'threadId':'t','turnId':'turn'}, timeout=5)
            self.assertFalse(service.tool_started)
