"""Copilot's shared framed JSON-RPC transport and provider-owned sessions."""
import asyncio
from contextlib import suppress
import contextlib
import json
import time
import uuid

from .connections import CopilotProbe, copilot_executable, normalize_host
from .rpc import DeltaBatch, ProviderUnavailableBeforeSend, RpcError
from .provider_runtime import ProviderRuntime
from .state import retain_latest_message


class CopilotRequestUncertain(RpcError):
    pass


class CopilotRuntime(CopilotProbe, ProviderRuntime):
    def __init__(self, state, directory, expected_host, on_request):
        super().__init__()
        self.state, self.directory = state, directory
        self.expected_host, self.on_request = expected_host, on_request
        self.pending, self.sessions, self.tools = {}, {}, {}
        self.reader_task = None
        self.background = set()
        self.diff_jobs = {}
        self.diff_again = set()
        self.start_lock = asyncio.Lock()
        self.write_lock = asyncio.Lock()
        self.auth = {}

    @property
    def healthy(self):
        return bool(self.auth and self.process and self.process.returncode is None
                    and self.reader_task and not self.reader_task.done())

    async def ensure(self):
        async with self.start_lock:
            if self.healthy:
                return
            await self.close()
            executable = copilot_executable()
            if not executable:
                raise RpcError("Copilot CLI is not installed")
            try:
                await self.start(executable, str(self.directory), host=self.expected_host())
                self.reader_task = asyncio.create_task(self.read())
                ping = await self.call("ping", {})
                if ping.get("protocolVersion") != 3:
                    raise RpcError("This Copilot integration requires CLI protocol 3")
                auth = await self.call("auth.getStatus", {})
                host = normalize_host(auth["host"]) if isinstance(auth.get("host"), str) else None
                if not auth.get("isAuthenticated") or (self.expected_host() and host != self.expected_host()):
                    raise RpcError("Sign in to Copilot using the configured GitHub host")
                self.auth = {"host": host, "protocolVersion": ping["protocolVersion"]}
            except BaseException:
                await self.close()
                raise

    async def reset(self):
        async with self.start_lock:
            await self.close()

    async def send(self, message):
        async with self.write_lock:
            await super().send(message)

    async def call(self, method, params, timeout=30):
        self.sequence += 1
        rid = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[rid] = future
        try:
            async def exchange():
                await self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
                return await future
            return await asyncio.wait_for(exchange(), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as error:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.send({"jsonrpc": "2.0", "method": "$/cancelRequest", "params": {"id": rid}}), 1)
            if isinstance(error, asyncio.CancelledError):
                raise
            raise CopilotRequestUncertain("Copilot request timed out; inspect the agent before retrying")
        except (OSError, AttributeError) as error:
            self.auth = {}
            raise CopilotRequestUncertain("Copilot transport closed; delivery may be incomplete") from error
        finally:
            self.pending.pop(rid, None)
            if future.done() and not future.cancelled():
                future.exception()

    async def read(self):
        def emit_delta(method, params):
            tid = params.pop("threadId")
            self.emit(tid, method, **params)

        batch = DeltaBatch(emit_delta)
        frames = 0
        try:
            while True:
                header = await self.process.stdout.readuntil(b"\r\n\r\n")
                if len(header) > 8192:
                    raise ValueError("Header too large")
                fields = dict(line.split(b":", 1) for line in header.strip().split(b"\r\n"))
                size = int(next(v for k, v in fields.items() if k.lower() == b"content-length"))
                if not 0 < size <= 4 * 1024 * 1024:
                    raise ValueError("Message too large")
                message = json.loads(await self.process.stdout.readexactly(size))
                frames += 1
                if message.get("method") == "session.event" and "id" not in message:
                    params = message.get("params") or {}
                    event = params.get("event") or {}
                    tid = "copilot-" + str(params.get("sessionId", ""))
                    if tid in self.sessions and event.get("type") == "assistant.message_delta":
                        data = event.get("data") or {}
                        self.state.thread(tid)["lastProviderEvent"] = time.time()
                        batch.add("item/agentMessage/delta", {"threadId": tid,
                                  "itemId": data.get("messageId") or event.get("id"), "delta": data.get("deltaContent", "")})
                        if frames % 64 == 0:
                            await asyncio.sleep(0)
                        continue
                batch.flush()
                if "method" in message:
                    await self.incoming(message)
                else:
                    future = self.pending.get(message.get("id"))
                    if future and not future.done():
                        if "error" in message:
                            future.set_exception(RpcError("Copilot rejected the request (code %s)" % message["error"].get("code", "unknown")))
                        else:
                            future.set_result(message.get("result", {}))
                if frames % 64 == 0:
                    await asyncio.sleep(0)
        except (Exception, asyncio.CancelledError):
            with suppress(Exception):
                batch.flush()
            self.auth = {}
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RpcError("Copilot disconnected; the prompt was not retried"))
            for tid in list(self.sessions):
                t = self.state.data["threads"].get(tid)
                if t and t.get("status", {}).get("type") == "active":
                    self.finish(tid, "interrupted")
                    retain_latest_message(t, "Copilot disconnected before completing the turn.", "disconnect-" + tid)
            self.sessions.clear()
            self.tools.clear()

    async def incoming(self, message):
        method, p = message["method"], message.get("params", {})
        tid = "copilot-" + str(p.get("sessionId", ""))
        if tid not in self.sessions:
            orphan = self.state.data["threads"].get(tid)
            if orphan and orphan.get("status", {}).get("type") == "active":
                self.finish(tid, "interrupted")
                orphan["activity"] = "Orphaned Copilot turn detected and stopped"
                retain_latest_message(orphan, "An orphaned Copilot turn was stopped.", "orphan-" + tid)
                self.state.dirty = True
            if "id" in message:
                await self.send({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Unknown session"}})
            return
        if method == "session.event":
            self.event(tid, p.get("event", {}))
        elif method == "userInput.request" and "id" in message:
            rid = "copilot-input-" + str(message["id"])
            self.on_request({"id": rid, "provider": "copilot", "wireId": message["id"],
                             "method": "item/tool/requestUserInput", "params": {"threadId": tid,
                             "questions": [{"id": "answer", "header": "Copilot", "question": p.get("question", ""),
                                            "options": [{"label": c, "description": ""} for c in (p.get("choices") or [])]}]}})
        elif "id" in message:
            await self.send({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Unsupported client request"}})






    def event(self, tid, event):
        kind, data = event.get("type"), event.get("data", {})
        thread = self.state.thread(tid)
        thread['lastProviderEvent'] = time.time()
        iid = data.get("messageId") or data.get("toolCallId") or event.get("id")
        if kind == "assistant.message_delta":
            if data.get("deltaContent", "").strip():
                thread["providerReplyTurnId"] = thread.get("turnId")
            self.emit(tid, "item/agentMessage/delta", itemId=iid, delta=data.get("deltaContent", ""))
        elif kind == "assistant.message":
            if data.get("content", "").strip():
                thread["providerReplyTurnId"] = thread.get("turnId")
            self.emit(tid, "item/completed", item={"id": iid, "type": "agentMessage", "text": data.get("content", "")})
        elif kind in ("tool.execution_start", "tool.execution_partial_result", "tool.execution_complete"):
            key = (tid, iid)
            if kind.endswith("start"):
                args = data.get("arguments") or {}
                self.tools[key] = {"name": data.get("toolName", "Copilot tool"),
                    "startedAt": time.time(),
                    "path": args.get("path") if isinstance(args, dict) else None,
                    "command": args.get("command") if isinstance(args, dict) else None, "output": ""}
            tool = self.tools.get(key, {"name": "Copilot tool", "output": ""})
            if kind.endswith("partial_result"):
                tool["output"] = (tool["output"] + data.get("partialOutput", ""))[-30000:]
            if kind.endswith("complete"):
                result = data.get("result") or {}
                content = result.get("content") if isinstance(result, dict) else None
                if isinstance(content, str):
                    tool["output"] = content[-30000:]
                elif data.get("error"):
                    tool["output"] = str(data["error"].get("message", "Tool failed"))[-30000:]
            status = "completed" if kind.endswith("complete") and data.get("success") else "failed" if kind.endswith("complete") else "running"
            if tool.get("command"):
                item = {"id": iid, "type": "commandExecution", "command": tool["command"], "aggregatedOutput": tool["output"], "status": status}
            else:
                item = {"id": iid, "type": "dynamicToolCall", "tool": tool["name"], "output": tool["output"], "status": status}
            self.emit(tid, "item/completed", item=item)
            if kind.endswith("partial_result"):
                self.state.thread(tid)["activity"] = tool["name"] + " · streaming output"
                self.state.thread(tid)["lastActivity"] = time.time()
            if kind.endswith("complete"):
                self.tools.pop(key, None)
                path = tool.get("path")
                if path and tool["name"] in ("create", "edit", "str_replace_editor", "delete_file"):
                    self.emit(tid, "item/completed", item={"id": iid + "-file", "type": "fileChange", "status": status,
                              "changes": [{"path": path, "kind": {"type": "add" if tool["name"] == "create" else "delete" if tool["name"] == "delete_file" else "update"}}]})
                self.request_changes(tid)
        elif kind == "permission.requested" and not data.get("resolvedByHook"):
            permission = data.get("permissionRequest", {})
            rid = "copilot-permission-" + tid + "-" + data["requestId"]
            self.on_request({"id": rid, "provider": "copilot", "permissionId": data["requestId"],
                             "method": "item/commandExecution/requestApproval", "params": {
                                 "threadId": tid, "availableDecisions": ["accept", "cancel"],
                                 "command": permission.get("fullCommandText") or permission.get("path") or permission.get("kind", "Tool permission"),
                                 "reason": permission.get("intention") or "Copilot requests permission for this operation",
                                 "permission": permission}})
        elif kind == "permission.completed":
            self.state.requests.pop("copilot-permission-" + tid + "-" + str(data.get("requestId")), None)
            self.refresh_waiting(tid)
        elif kind == "session.idle":
            turn_id = thread.get("turnId")
            if turn_id and thread.get("providerReplyTurnId") != turn_id:
                retain_latest_message(thread, "Copilot ended the turn without a reply. Review before retrying.",
                                      "no-reply-" + turn_id)
                self.finish(tid, "failed")
            else:
                self.finish(tid, "completed")
            self.clear_turn_tools(tid)
        elif kind == "session.error":
            t = self.state.thread(tid)
            retain_latest_message(t, "Copilot could not complete the turn. Review before retrying.",
                                  "error-" + str(t.get("turnId") or iid))
            self.finish(tid, "failed")
            self.clear_turn_tools(tid)
            t["activity"] = "Copilot provider error"
            self.emit(tid, "item/completed", item={"id": str(uuid.uuid4()), "type": "agentMessage",
                      "text": "Copilot could not complete this turn. Check its connection and model access before retrying."})


    async def respond(self, request, response):
        tid = request["params"]["threadId"]
        if "permissionId" in request:
            decision = response.get("decision")
            if decision not in ("accept", "cancel", "decline"):
                raise ValueError("Choose approve once or decline")
            result = await self.call("session.permissions.handlePendingPermissionRequest", {
                "sessionId": tid[8:], "requestId": request["permissionId"],
                "result": {"kind": "approve-once", "approvedInteractively": True} if decision == "accept" else {"kind": "reject"}})
            if result.get("success") is False:
                self.state.requests.pop(str(request["id"]), None)
                self.refresh_waiting(tid)
                raise ValueError("This Copilot request is no longer pending")
        else:
            answers = response.get("answers", {}).get("answer", {}).get("answers", [])
            if not answers:
                raise ValueError("Enter an answer")
            await self.send({"jsonrpc": "2.0", "id": request["wireId"], "result": {"answer": "\n".join(answers), "wasFreeform": True}})
        self.state.requests.pop(str(request["id"]), None)
        self.refresh_waiting(tid)
        return {}

    async def configure_access(self, t, config):
        autonomous = config.get("copilotAccess") == "Autonomous"
        await self.call("session.permissions.configure", {"sessionId": t["id"][8:],
            "approveAllToolPermissionRequests": autonomous, "approveAllReadPermissionRequests": autonomous,
            "paths": {"unrestricted": autonomous, "workspacePath": t.get("setupCwd") or t["cwd"]}})
        t["reportedAccess"] = {"provider": "copilot", "copilotAccess": config.get("copilotAccess", "Ask"),
                               "approvalPolicy": "Autonomous" if autonomous else "Ask"}
        self.state.dirty = True

    async def rebind(self, t, cwd, config):
        await self.ensure()
        tid = t['id']
        if tid in self.sessions:
            await self.call('session.detach', {'sessionId': tid[8:]})
            self.sessions.pop(tid, None)
        params = {'sessionId': tid[8:], 'workingDirectory': cwd, 'streaming': True,
                  'requestPermission': True, 'requestUserInput': True}
        if config['model']:
            params['model'] = config['model']
        result = await self.call('session.resume' if t.get('copilotCreated') else 'session.create', params)
        if result.get('sessionId') != tid[8:]:
            raise RpcError('Copilot returned a different session identifier')
        self.sessions[tid] = (cwd, config['model'])
        await self.configure_access({**t, 'cwd': cwd, 'setupCwd': cwd}, config)
        t['copilotCreated'] = True

    def clear_turn_tools(self, tid):
        for key in [key for key in self.tools if key[0] == tid]:
            self.tools.pop(key, None)

    async def check_health(self):
        now = time.time()
        for tid, thread in list(self.state.data['threads'].items()):
            if thread.get('provider') != 'copilot' and not tid.startswith('copilot-'):
                continue
            if thread.get('status', {}).get('type') != 'active':
                continue
            if tid not in self.sessions or not self.process or self.process.returncode is not None:
                turn_id = thread.get("turnId")
                self.finish(tid, 'interrupted')
                self.clear_turn_tools(tid)
                thread['activity'] = 'Orphaned Copilot turn recovered; send a new message to continue'
                retain_latest_message(thread, 'An orphaned Copilot turn was recovered.', 'health-orphan-' + str(turn_id or tid))
                continue
            if any(r.get('params', {}).get('threadId') == tid for r in self.state.requests.values()):
                continue
            tool_timeout = max(1, float(self.state.data['settings'].get('providerToolTimeout', 300)))
            expired = any(key[0] == tid and now - tool.get('startedAt', now) > tool_timeout
                          for key, tool in self.tools.items())
            started = thread.get('startedAt') or now
            last_event = thread.get('lastProviderEvent') or 0
            quiet = now - max(started, last_event) > (60 if last_event < started else 600)
            if expired or quiet or (thread.get('deliveryUncertainAt') or now) < now - 30:
                turn_id = thread.get("turnId")
                try:
                    await self.call('session.abort', {'sessionId': tid[8:]}, timeout=5)
                except Exception:
                    # This is our own runtime only; all affected turns are interrupted.
                    await self.reset()
                self.finish(tid, 'interrupted')
                # Tool calls belong to the completed turn. Keeping an expired
                # entry here makes every later turn for the same agent look
                # timed out immediately, permanently wedging the session.
                self.clear_turn_tools(tid)
                thread.pop('deliveryUncertainAt', None)
                thread['activity'] = 'Provider/tool timeout; cancelled without replaying the prompt'
                retain_latest_message(thread, 'The provider or tool timed out; the prompt was not replayed.', 'timeout-' + str(turn_id or tid))

    async def message(self, t, text, config, context, client_id=None):
        try:
            await self.ensure()
        except (OSError, RpcError) as error:
            raise ProviderUnavailableBeforeSend("Copilot runtime is unavailable; prompt has not been sent") from error
        tid = t["id"]
        cwd = t.get("setupCwd") or t["cwd"]
        signature = (cwd, config["model"])
        active = t.get("status", {}).get("type") == "active"
        if active and tid not in self.sessions:
            self.finish(tid, "interrupted")
            active = False
        if tid not in self.sessions or (not active and self.sessions[tid] != signature):
            if tid in self.sessions:
                await self.call("session.detach", {"sessionId": tid[8:]})
            params = {"sessionId": tid[8:], "workingDirectory": cwd, "streaming": True,
                      "requestPermission": True, "requestUserInput": True}
            if config["model"]:
                params["model"] = config["model"]
            self.sessions[tid] = signature
            try:
                result = await self.call("session.resume" if t.get("copilotCreated") else "session.create", params)
                if result.get("sessionId") != tid[8:]:
                    raise RpcError("Copilot returned a different session identifier")
                t["copilotCreated"] = True
                self.state.save()

            except Exception:
                self.sessions.pop(tid, None)
                raise
        if not active:
            await self.configure_access(t, config)
        # Tool events may arrive before session.send returns. Resolve their paths
        # against the actual session workspace from the beginning of the turn.
        t["cwd"] = cwd
        turn_id = t.get("turnId") or str(uuid.uuid4())
        if not active:
            t.pop("lastProviderEvent", None)
            self.emit(tid, "turn/started", turn={"id": turn_id})
        prompt = "Application instructions:\n" + "\n\n".join(v["value"] for v in context.values()) + "\n\nUser message:\n" + text
        item_id = client_id or str(uuid.uuid4())
        self.emit(tid, "item/completed", item={"id": item_id, "clientId": client_id, "type": "userMessage", "delivery": "sending", "content": [{"text": text}]})
        try:
            result = await self.call("session.send", {"sessionId": tid[8:], "prompt": prompt,
                                     "displayPrompt": text, "mode": "immediate"})
        except CopilotRequestUncertain:
            t["activity"] = "Delivery unconfirmed; inspect or interrupt before retrying"
            t['deliveryUncertainAt'] = time.time()
            for item in t["items"]:
                if item.get("id") == item_id:
                    item["delivery"] = "unconfirmed"
            raise
        except Exception:
            if not active:
                self.finish(tid, "failed")
            raise
        if not active:
            t["model"] = config["model"] or t.get("model")
        t["cwd"] = cwd
        for item in t['items']:
            if item.get('id') == item_id and item.get("delivery") != "retryable":
                item['delivery'] = 'steered' if active else 'accepted'
        self.state.dirty = True
        return result

    async def close(self):
        self.auth = {}
        if self.owner and self.process:
            await self.owner.refresh()
        if self.reader_task:
            self.reader_task.cancel()
            await asyncio.gather(self.reader_task, return_exceptions=True)
            self.reader_task = None
        self.sessions.clear()
        self.tools.clear()
        for task in list(self.background):
            task.cancel()
        await asyncio.gather(*self.background, return_exceptions=True)
        self.background.clear()
        self.diff_jobs.clear()
        self.diff_again.clear()
        await super().close()
