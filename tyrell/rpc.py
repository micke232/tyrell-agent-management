"""Multiplexed JSON-RPC for an owned stdio server or a legacy daemon proxy."""
import asyncio
import contextlib
import json

from .websocket import WebSocket
from .owned_processes import stop_group


class RpcError(RuntimeError):
    pass


class ProviderUnavailableBeforeSend(RpcError):
    """The prompt has not been submitted to the provider."""


class DeltaBatch:
    """Combine adjacent deltas in one loop tick and flush before a control event."""
    LIMIT = 30000

    def __init__(self, emit):
        self.emit = emit
        self.pending = None
        self.parts = []
        self.callback = None

    def add(self, method, params):
        text = params.get("delta")
        if not isinstance(text, str) or not params.get("itemId"):
            self.flush()
            self.emit(method, params)
            return
        key = method, {name: value for name, value in params.items() if name != "delta"}
        if key != self.pending or len(self.parts) >= 64:
            self.flush()
            self.pending = key
            self.callback = asyncio.get_running_loop().call_soon(self.flush)
        self.parts.append(text[-self.LIMIT:])

    def flush(self):
        if self.callback:
            self.callback.cancel()
            self.callback = None
        if self.pending is None:
            return
        method, params = self.pending
        parts, self.parts = self.parts, []
        self.pending = None
        self.emit(method, {**params, "delta": "".join(parts)[-self.LIMIT:]})


class Rpc:
    def __init__(self, command, on_event, on_request, env=None, owner=None):
        self.owner = owner
        self.command = command
        self.env = env
        self.on_event = on_event
        self.on_request = on_request
        self.pending = {}
        self.sequence = 0
        self.process = None
        self.reader_task = None
        self.stderr_task = None
        self.stderr = ""
        self.websocket = None
        self.closing = asyncio.Lock()
        self.transport_failed = False

    @property
    def healthy(self):
        return bool(not self.transport_failed and self.process and self.process.returncode is None
                    and self.reader_task and not self.reader_task.done())

    async def connect(self):
        self.process = await asyncio.create_subprocess_exec(
            *self.command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=32 * 1024 * 1024, env=self.env, start_new_session=True)
        if self.owner:
            await self.owner.register(self.process)
        self.stderr_task = asyncio.create_task(self.read_stderr())
        if "proxy" in self.command:
            self.websocket = WebSocket(self.process.stdout, self.process.stdin)
            try:
                await self.websocket.handshake()
            except asyncio.IncompleteReadError as error:
                # EOF during the HTTP upgrade must enter the service retry loop.
                if self.stderr_task:
                    try:
                        await asyncio.wait_for(asyncio.shield(self.stderr_task), .5)
                    except asyncio.TimeoutError:
                        pass
                raise RpcError("Codex proxy disconnected during handshake. " + self.stderr[-500:]) from error
        self.reader_task = asyncio.create_task(self.read())
        await self.call("initialize", {"clientInfo": {"name": "tyrell", "title": "Tyrell Agent Management", "version": "0.1.0"},
                                       "capabilities": {"experimentalApi": True}})
        await self.send({"method": "initialized"})

    async def send(self, value):
        if not self.process or self.process.returncode is not None:
            raise RpcError("Codex connection is closed")
        try:
            if self.websocket:
                await self.websocket.send(json.dumps(value))
            else:
                self.process.stdin.write((json.dumps(value) + "\n").encode())
                await self.process.stdin.drain()
        except OSError as error:
            self.transport_failed = True
            raise RpcError("Codex transport closed; delivery may be incomplete") from error

    async def call(self, method, params, timeout=45):
        self.sequence += 1
        rid = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[rid] = future
        try:
            async def exchange():
                await self.send({"id": rid, "method": method, "params": params})
                return await future
            return await asyncio.wait_for(exchange(), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as error:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.send({"method": "$/cancelRequest", "params": {"id": rid}}), 1)
            if isinstance(error, asyncio.CancelledError):
                raise
            raise RpcError("Codex timed out for " + method + ". Check status before retrying; it may have been accepted.")
        finally:
            self.pending.pop(rid, None)
            if future.done() and not future.cancelled():
                future.exception()

    async def read_stderr(self):
        while True:
            chunk = await self.process.stderr.read(4096)
            if not chunk:
                return
            self.stderr = (self.stderr + chunk.decode(errors="replace"))[-4000:]

    async def read(self):
        batch = DeltaBatch(self.on_event)
        frames = 0
        try:
            while True:
                line = await self.websocket.read() if self.websocket else await self.process.stdout.readline()
                if not line:
                    break
                value = json.loads(line)
                frames += 1
                method = value.get("method")
                if ("id" not in value and method in ("item/agentMessage/delta", "item/reasoning/summaryTextDelta",
                                                     "item/plan/delta", "item/commandExecution/outputDelta")):
                    batch.add(method, value.get("params", {}))
                    if frames % 64 == 0:
                        await asyncio.sleep(0)
                    continue
                batch.flush()
                if "method" in value:
                    if "id" in value:
                        self.on_request(value)
                    else:
                        self.on_event(value["method"], value.get("params", {}))
                elif value.get("id") in self.pending:
                    f = self.pending[value["id"]]
                    if not f.done():
                        if "error" in value:
                            f.set_exception(RpcError(value["error"].get("message", str(value["error"]))))
                        else:
                            f.set_result(value.get("result", {}))
                if frames % 64 == 0:
                    await asyncio.sleep(0)
        except asyncio.IncompleteReadError:
            pass
        finally:
            try:
                batch.flush()
            finally:
                for f in self.pending.values():
                    if not f.done():
                        f.set_exception(RpcError("Codex server disconnected. " + self.stderr[-500:]))

    async def close(self):
        async with self.closing:
            self.transport_failed = True
            if self.process and self.owner:
                await self.owner.cleanup(self.process.pid)
            await stop_group(self.process)
            self.process = None
            tasks = [task for task in (self.reader_task, self.stderr_task) if task]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
