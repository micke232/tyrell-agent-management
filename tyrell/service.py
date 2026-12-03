import asyncio
import contextlib
import fcntl
import json
import os
import signal
import shutil
import sys
import time
import uuid
from collections import OrderedDict
from pathlib import Path

from .rpc import ProviderUnavailableBeforeSend, Rpc, RpcError
from .message_intent import quick_reply, CURRENT_MESSAGE
from .owned_processes import OwnedProcesses
from .workspace_move import WorkspaceMoves, intent as workspace_intent
from .codex_storage import environment as codex_environment
from . import __version__
from .hub_settings import local_report
from .state import State, background_jobs, recover_messages_after_restart, retain_latest_message, trim_items
from .agent_setup import reconcile_engine
from .quotas import codex_quota
from .skills import provider_catalogue, instructions as skill_instructions
from .progress import PROGRESS_CONTEXT, INTERVENTION_CONTEXT, plan_only_stop
from .worktrees import create_worktree, git
from .connections import CopilotConnection, normalize_host
from .processes import inventory, choose_port
from .handoff import prepare as prepare_handoff
from .workspace_changes import git_bytes, changes as workspace_changes
from .files_view import workspace_root
from .checkout_delivery import deliver as deliver_checkout, is_delivery_instruction, is_worktree_instruction
from urllib.parse import urlparse
from .copilot_runtime import CopilotRuntime
from .opencode_runtime import OpenCodeRuntime
from .agent_setup import (discover_project, effective_config, instruction_text, model_info,
                          discover_git, target_entity, validate_engine, validate_patch, guidance_conflicts, project_root)


SOURCE_KINDS = ["cli", "vscode", "exec", "appServer", "subAgent", "subAgentReview", "subAgentCompact", "subAgentThreadSpawn", "subAgentOther", "unknown"]


class MigrationBusy(RpcError):
    pass


class Service(WorkspaceMoves):
    def __init__(self, directory, command):
        self.state = State(directory)
        self.directory = Path(directory)
        self.owned_processes = OwnedProcesses(self.directory)
        self.command = command
        self.private_codex = command[1:] == ["app-server", "proxy"]
        self.codex_env = None
        self.codex_home = None
        if self.private_codex:
            self.codex_env, self.codex_home = codex_environment(self.directory)
            self.command = [command[0], "app-server", "--stdio", "-c", "sqlite_home=" + json.dumps(str(self.codex_home)), "-c", "log_dir=" + json.dumps(str(self.codex_home / "log"))]
        self.legacy_command = command
        self.using_private = self.private_codex
        self.rpc = None
        self.subscribed = set()
        self.observed = set()
        self.selected = set()
        self.locks = {}
        self.caffeine = None
        self.sleep_error = None
        self.stop = None
        self.copilot = CopilotConnection()
        self.copilot_runtime = CopilotRuntime(self.state, self.directory,
            lambda: self.state.data["settings"].get("copilotHost"), self.on_request)
        self.copilot_runtime.owner = self.owned_processes
        self.opencode = OpenCodeRuntime(self.state, self.directory, self.on_request)
        self.opencode.owner = self.owned_processes
        self.process_inventory = {}
        self.snapshot_frames = OrderedDict()
        self.installation = {}
        self.codex_quota = {}
        self.quota_due = 0
        self.skill_catalogues = {}
        self.skills_requested = None
        self.skill_locks = {}
        self.background_errors = {}
        self.codex_wake = asyncio.Event()
        self.tool_started = {}
        self.workspace_git = {}
        self.workspace_requested = None
        self.workspace_requested_at = 0
        self.files_requested = None
        self.setup_requested = None
        self.files_browser = None
        self.process_requested_at = 0

    def owns_thread(self, tid):
        seen = set()
        task_threads = {task.get("threadId") for task in self.state.data["tasks"] if task.get("threadId")}
        while tid and tid not in seen:
            seen.add(tid)
            entity = self.state.data["threads"].get(tid) or self.state.data["archived"].get(tid) or {}
            # Older Hub agents predate the managed flag. A Hub-created worktree
            # is ownership evidence; merely appearing in the old catalog is not.
            if entity.get("managed") or tid in task_threads:
                return True
            worktree = (entity.get("agentWorktree") or {}).get("root")
            legacy_owned = bool(worktree and (self.directory / "worktrees").resolve() in Path(worktree).resolve().parents)
            if legacy_owned:
                return True
            tid = entity.get("parentThreadId")
        return False

    def receive_message(self, thread, text, client_id, steering=False):
        client_id = client_id or str(uuid.uuid4())
        seen = thread.setdefault("receivedMessageIds", {})
        existing = next((item for item in thread.get("items", []) if item.get("clientId") == client_id), None)
        if existing:
            return existing, True
        if client_id in seen:
            return {"delivery": seen[client_id]}, True
        item = {"id": client_id, "clientId": client_id, "type": "userMessage", "text": text,
                "delivery": "steeringReceived" if steering else "received", "local": True,
                "receivedAt": time.time()}
        thread.setdefault("items", []).append(item)
        seen[client_id] = item["delivery"]
        thread["items"] = trim_items(thread["items"])
        self.state.save()
        return item, False

    def message_delivery(self, thread, client_id, delivery):
        item = next((item for item in thread.get("items", []) if item.get("clientId") == client_id), None)
        if item and (item.get("delivery") != "retryable" or delivery == "answered"):
            item["delivery"] = delivery
            thread.setdefault("receivedMessageIds", {})[client_id] = delivery
        self.state.save()

    def message_failure(self, thread, client_id, reason):
        retain_latest_message(thread, reason, client_id, client_id)
        self.state.save()

    def adopt_child(self, info):
        parent = info.get("parentThreadId")
        if parent and self.owns_thread(parent):
            child = self.state.merge_thread(info)
            child.update(managed=True, codexStorage="private" if self.using_private else "legacy")
            return True
        return False

    def is_copilot(self, tid):
        return (self.state.data["threads"].get(tid) or self.state.data["archived"].get(tid) or {}).get("provider") == "copilot"

    def checkout_users(self, destination, exclude=None):
        destination = Path(destination).resolve()
        users = [t.get("name") or tid for tid, t in self.state.data["threads"].items()
                 if tid != exclude and not t.get("agentWorktree")
                 and Path(workspace_root(t)).resolve() == destination]
        users.extend(task.get('title') or task['id'] for task in self.state.data['tasks']
                     if task.get('status') == 'starting' and task.get('threadId') != exclude
                     and task.get('cwd') and Path(task['cwd']).resolve() == destination)
        return users


    def is_external(self, tid):
        return (self.state.data["threads"].get(tid) or self.state.data["archived"].get(tid) or {}).get("provider") in ("copilot", "opencode")

    def models_for(self, entity):
        if entity.get("provider") == "opencode":
            return [{"model": m["id"], "displayName": m["name"], "supportedReasoningEfforts": []} for m in self.opencode.status.get("models", [])]
        if entity.get("provider") == "copilot":
            return [{"model": m["id"], "displayName": m["name"], "supportedReasoningEfforts": []}
                    for m in self.copilot.status.get("models", [])]
        return self.state.models

    def reconcile_model(self, thread, config=None):
        target = ("archive:" if thread["id"] in self.state.data["archived"] else "thread:") + thread["id"]
        if config is None:
            config = effective_config(self.state.data, target)
        provider = thread.get("provider", "codex")
        # An empty saved override means the user or a previous migration chose the default.
        reported = None if "model" in thread.get("agentConfig", {}) else thread.get("model")
        resolved, old = reconcile_engine(config, self.models_for(thread), provider, reported)
        if old is not None:
            thread.setdefault("agentConfig", {}).update({key: resolved[key] for key in ("model", "effort", "tier")})
            new = resolved["model"] or "provider default"
            thread.update(nextModel=resolved["model"], nextEffort="")
            thread.setdefault("modelHistory", []).append({"oldModel": old, "newModel": new,
                "provider": provider, "reason": "catalogRemoval", "timestamp": time.time()})
            thread.setdefault("items", []).append({"id": "model-change-" + str(uuid.uuid4()),
                "type": "appNotice", "local": True,
                "text": f"Saved model {old} is no longer available. Next turn uses {new}."})
            self.state.save()
        return resolved

    def reconcile_catalogs(self, provider=None):
        for collection in ("threads", "archived"):
            for thread in self.state.data[collection].values():
                if (self.owns_thread(thread["id"]) and not thread.get("externalWriter")
                        and (provider is None or thread.get("provider", "codex") == provider)):
                    self.reconcile_model(thread)

    def catalog_ready(self, thread):
        provider = thread.get("provider", "codex")
        if provider == "codex":
            return self.state.connected and bool(self.state.models)
        return bool(self.models_for(thread))

    async def drain_catalog_queue(self):
        for tid, thread in list(self.state.data["threads"].items()):
            if not self.owns_thread(tid) or tid in self.state.data["hidden"]:
                continue
            continuation = thread.get("planContinuation")
            if continuation and self.catalog_ready(thread) and thread.get("status", {}).get("type") == "idle":
                thread.pop("planContinuation", None)
                self.state.save()
                try:
                    await self.dispatch({"action": "send", "threadId": tid,
                        "text": "Continue with the implementation already requested in the preceding message. Follow the saved plan and begin the work.",
                        "clientId": continuation})
                except (ValueError, RpcError, OSError):
                    pass  # The send path retains a visible retry receipt.
            item = next((item for item in thread.get("items", [])
                         if item.get("delivery") == "waitingCatalog"), None)
            if item is None:
                continue
            if time.time() >= item.get("receivedAt", 0) + 120:
                self.message_failure(thread, item["clientId"], "Provider was unavailable for two minutes. Retry when the runtime is healthy.")
                continue
            if not self.catalog_ready(thread):
                continue
            try:
                await self.dispatch({"action": "send", "threadId": tid, "text": item["text"],
                    "clientId": item["clientId"], "intervention": item.get("intervention", False)},
                    resume_catalog=True)
            except Exception:
                self.message_failure(thread, item["clientId"], "Queued message could not be processed. Review before retrying.")

    async def monitor_catalog_queue(self):
        while not self.stop.is_set():
            await self.drain_catalog_queue()
            await asyncio.sleep(2)

    def clear_codex_requests(self):
        for key, request in list(self.state.requests.items()):
            if request.get("provider") not in ("copilot", "opencode"):
                self.state.requests.pop(key, None)

    def providers(self):
        codex_healthy = self.state.connected and bool(getattr(self.rpc, "healthy", False))
        copilot_healthy = self.copilot_runtime.healthy
        opencode_healthy = self.opencode.healthy
        return {
            "codex": {"name": "Codex", "connected": codex_healthy, "runtimeHealthy": codex_healthy,
                      "runtimePid": self.rpc.process.pid if codex_healthy else None,
                      "status": "connected" if codex_healthy else "connecting",
                      "quota": self.codex_quota if self.state.connected else {},
                      "sessionStorage": "private" if self.using_private else "migrationPending" if self.private_codex else "custom",
                      "models": [{"id": m["model"], "name": m.get("displayName") or m["model"]}
                                 for m in self.state.models] if self.state.connected else []},
            "opencode": {**self.opencode.status, "runtimeHealthy": opencode_healthy,
                         "connected": self.opencode.status["connected"] and opencode_healthy},
            "copilot": {**self.copilot.status, "runtimeHealthy": copilot_healthy,
                        "runtimePid": self.copilot_runtime.process.pid if copilot_healthy else None,
                        "connected": self.copilot.status["connected"] and copilot_healthy,
                        "expectedHost": self.state.data["settings"].get("copilotHost"),
                        "repositoryVerification": self.state.data["settings"].get("repositoryVerification")},
        }

    def on_request(self, request):
        tid = request.get("params", {}).get("threadId")
        if tid and not self.owns_thread(tid):
            return
        if tid:
            self.state.thread(tid)["providerActivityAt"] = time.time()
        self.state.requests[str(request["id"])] = request
        if tid:
            t = self.state.thread(tid)
            flag = "waitingOnUserInput" if "requestUserInput" in request["method"] else "waitingOnApproval"
            t["status"] = {"type": "active", "activeFlags": [flag]}

    async def pages(self, method, params):
        values = []
        while True:
            result = await self.rpc.call(method, params)
            values.extend(result.get("data", []))
            cursor = result.get("nextCursor")
            if not cursor:
                return values
            params = {**params, "cursor": cursor}

    async def refresh(self):
        async with self.locks.setdefault("catalog", asyncio.Lock()):
            await self.refresh_unlocked()

    async def refresh_unlocked(self):
        threads = await self.pages("thread/list", {"limit": 100, "sortKey": "updated_at", "sourceKinds": SOURCE_KINDS})
        for info in threads:
            if not self.owns_thread(info["id"]) and not self.adopt_child(info):
                continue
            if self.state.data["archived"].pop(info["id"], None) is not None:
                self.state.dirty = True
            if not self.state.thread(info["id"]).get("workspaceMovePending"):
                self.state.merge_thread(info)
        for tid, t in list(self.state.data["threads"].items()):
            if self.owns_thread(tid) and (t.get("managed") or tid in self.selected or t.get("status", {}).get("type") == "active") and tid not in self.subscribed:
                try:
                    await self.subscribe(tid)
                except RpcError as error:
                    t["activity"] = str(error)
        for task in self.state.data["tasks"]:
            if task["status"] == "running":
                t = self.state.data["threads"].get(task.get("threadId"), {})
                if t.get("status", {}).get("type") != "active" and t.get("lastTurnStatus"):
                    task["status"] = t["lastTurnStatus"]
                    self.state.dirty = True

    async def archives(self):
        infos = await self.pages("thread/list", {"archived": True, "limit": 100, "sortKey": "updated_at", "sourceKinds": SOURCE_KINDS})
        infos = [info for info in infos if self.owns_thread(info["id"])]
        ids = {info["id"] for info in infos}
        for tid in list(self.state.data["archived"]):
            if tid not in ids and not self.is_external(tid):
                self.state.data["archived"].pop(tid, None)
        for info in infos:
            tid = info["id"]
            old = self.state.data["threads"].pop(tid, None)
            if old:
                self.state.data["archived"][tid] = old
            self.state.merge_thread(info, collection="archived")
            self.subscribed.discard(tid)
            self.selected.discard(tid)
        self.state.save()
        return {"archived": {tid: t for tid, t in self.state.data["archived"].items() if self.owns_thread(tid)}}

    async def subscribe(self, tid):
        if not self.owns_thread(tid):
            raise ValueError("This session belongs to another application")
        if self.is_external(tid):
            self.subscribed.add(tid)
            return self.state.thread(tid)
        if tid in self.observed:
            result = await self.rpc.call("thread/read", {"threadId": tid, "includeTurns": True})
            t = self.state.merge_thread(result["thread"], history=True)
            t["externalWriter"] = True
            return t
        try:
            result = await self.rpc.call("thread/resume", {"threadId": tid})
        except RpcError as error:
            if "already has an active writer" not in str(error).lower():
                raise
            result = await self.rpc.call("thread/read", {"threadId": tid, "includeTurns": True})
            t = self.state.merge_thread(result["thread"], history=True)
            self.observed.add(tid)
            t["externalWriter"] = True
            return t
        self.state.thread(tid).pop("externalWriter", None)
        resumed = self.state.merge_thread(result["thread"], history=True)
        resumed["reportedAccess"] = {"sandbox": result.get("sandbox"), "approvalPolicy": result.get("approvalPolicy")}
        t = self.state.thread(tid)
        t["model"] = result.get("model", t.get("model"))
        t["reasoningEffort"] = result.get("reasoningEffort", t.get("reasoningEffort"))
        self.subscribed.add(tid)
        return t

    def codex_event(self, method, params):
        if method in ("account/rateLimits/updated", "account/updated"):
            self.quota_due = 0
            if method == "account/updated":
                self.codex_quota = {}
        tid = params.get("threadId") or params.get("thread", {}).get("id")
        if tid and not self.owns_thread(tid) and not self.adopt_child(params.get("thread", {})):
            return
        item = params.get('item', {})
        if tid and (method == "turn/plan/updated" or method.startswith("item/") and
                    (method not in ("item/started", "item/completed") or item.get("type") != "userMessage")):
            thread = self.state.thread(tid)
            if not params.get("turnId") or params["turnId"] == thread.get("turnId"):
                thread["providerActivityAt"] = time.time()
        key = (tid, item.get('id'))
        if method == 'item/started' and item.get('type') in ('mcpToolCall', 'dynamicToolCall'):
            self.tool_started[key] = time.monotonic()
        elif method == 'item/completed':
            self.tool_started.pop(key, None)
        elif method == 'turn/completed':
            self.tool_started = {k: v for k, v in self.tool_started.items() if k[0] != tid}
            if tid in self.state.data["threads"]:
                thread = self.state.thread(tid)
                turn = params["turn"]
                watch = thread.get("firstProviderWatch")
                if watch and watch["turnId"] == turn["id"]:
                    thread.pop("firstProviderWatch")
                    if turn["status"] != "completed" or not watch.get("answered"):
                        for client_id in watch["clientIds"]:
                            self.message_failure(thread, client_id, "Codex ended the turn without a confirmed reply. Review before retrying.")
        if tid and method == "item/completed" and item.get("type") == "agentMessage":
            thread = self.state.thread(tid)
            thread["lastProviderReplyAt"] = time.time()
            watch = thread.get("firstProviderWatch")
            if watch and params.get("turnId", watch["turnId"]) == watch["turnId"]:
                watch["answered"] = True
        self.state.event(method, params)
        if method == "turn/completed" and params.get("threadId"):
            self.copilot_runtime.request_changes(params["threadId"])

    async def monitor_files(self):
        while not self.stop.is_set():
            requested = self.files_requested
            if requested and time.monotonic() - requested[2] < 10:
                tid, root, _ = requested[:3]
                scope = requested[3] if len(requested) > 3 else "working"
                if root:
                    try:
                        result = await self.dispatch({"action": "files_open", "path": root, "scope": scope})
                        self.files_browser = {**result, "threadId": tid}
                    except (OSError, ValueError) as error:
                        self.files_browser = {"root": root, "records": {}, "threadId": tid, "error": str(error)}
                elif tid in self.state.data["threads"]:
                    self.copilot_runtime.request_changes(tid)
            await asyncio.sleep(3)

    async def migrate_codex_sessions(self):
        if not self.private_codex:
            return
        legacy = [t for bucket in ("threads", "archived") for t in self.state.data[bucket].values()
                  if self.owns_thread(t["id"]) and t.get("provider", "codex") == "codex"
                  and t.get("codexStorage") != "private"]
        if not legacy:
            return
        shared = Rpc(self.legacy_command, lambda *_: None, lambda *_: None)
        try:
            await shared.connect()
            infos = {}
            for t in legacy:
                tid = t["id"]
                info = (await shared.call("thread/read", {"threadId": tid, "includeTurns": False}))["thread"]
                infos[tid] = info
                if info.get("status", {}).get("type") == "active":
                    raise MigrationBusy("Waiting for existing Codex agents to finish before isolating their history from VS Code")
            for t in legacy:
                tid = t["id"]
                info = infos[tid]
                source = Path(info.get("path") or "")
                if not source.is_file():
                    raise RpcError("Cannot migrate this Codex agent: its saved session file is unavailable")
                destination = self.codex_home / "sessions" / source.name
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                # Keep the original until the private server has read the copy.
                if not destination.exists():
                    temporary = destination.with_suffix(".tmp")
                    shutil.copyfile(source, temporary)
                    os.chmod(temporary, 0o600)
                    temporary.replace(destination)
                saved_name = t.get("name")
                try:
                    result = await self.rpc.call("thread/resume", {"threadId": tid, "path": str(destination)})
                except RpcError as error:
                    if "already has an active writer" in str(error).lower():
                        raise MigrationBusy("Waiting for the existing session writer before migrating") from error
                    raise
                if result["thread"]["id"] != tid:
                    raise RpcError("Codex migration returned an unexpected session identifier")
                if saved_name:
                    await self.rpc.call("thread/name/set", {"threadId": tid, "name": saved_name})
                    t["name"] = saved_name
                if tid in self.state.data["archived"]:
                    await self.rpc.call("thread/archive", {"threadId": tid})
                # Archive the shared original; do not delete it or any IDE session.
                if tid in self.state.data["threads"]:
                    await shared.call("thread/archive", {"threadId": tid})
                t["codexStorage"] = "private"
                self.state.save()
        finally:
            await shared.close()

    async def connection_loop(self):
        failures = 0
        while not self.stop.is_set():
            if failures >= 3:
                await self.codex_wake.wait()
                failures = 0
            self.codex_wake.clear()
            if self.private_codex:
                self.codex_env, self.codex_home = codex_environment(self.directory)
            self.rpc = Rpc(self.command, self.codex_event, self.on_request, env=self.codex_env, owner=self.owned_processes)
            try:
                await self.rpc.connect()
                self.subscribed.clear()
                self.observed.clear()
                self.clear_codex_requests()
                self.using_private = self.private_codex
                migration_retry_at = 0
                try:
                    await self.migrate_codex_sessions()
                except RpcError as error:
                    if not isinstance(error, MigrationBusy) and "already has an active writer" not in str(error).lower():
                        raise
                    # Keep approvals, steering and output available until old turns finish.
                    await self.rpc.close()
                    self.rpc = Rpc(self.legacy_command, self.codex_event, self.on_request)
                    await self.rpc.connect()
                    self.using_private = False
                    migration_retry_at = time.monotonic() + 60
                self.state.models = await self.pages("model/list", {})
                await self.refresh()
                self.reconcile_catalogs("codex")
                catalog_due = time.monotonic() + 60
                self.state.connected = True
                self.state.error = None
                await self.recover_workspaces()
                while self.rpc.healthy and not self.stop.is_set():
                    await asyncio.sleep(5)
                    if not self.rpc.healthy:
                        break
                    await self.refresh()
                    failures = 0
                    if time.monotonic() >= catalog_due:
                        self.state.models = await self.pages("model/list", {})
                        self.reconcile_catalogs("codex")
                        catalog_due = time.monotonic() + 60
                    if self.private_codex and not self.using_private and time.monotonic() >= migration_retry_at and not any(
                            self.owns_thread(t["id"]) and t.get("provider", "codex") == "codex"
                            and t.get("status", {}).get("type") == "active"
                            for t in self.state.data["threads"].values()):
                        break
                if self.rpc.reader_task.done():
                    if not self.rpc.reader_task.cancelled():
                        self.rpc.reader_task.result()
                    raise RpcError("Codex server disconnected")
            except (OSError, ValueError, RpcError, asyncio.TimeoutError) as error:
                self.state.error = str(error)
            finally:
                failures += 1
                self.state.connected = False
                self.codex_quota = {}
                self.quota_due = 0
                self.clear_codex_requests()
                await self.rpc.close()
            try:
                await asyncio.wait_for(self.stop.wait(), 3)
            except asyncio.TimeoutError:
                pass

    async def monitor_workspace(self):
        while not self.stop.is_set():
            cwd = self.workspace_requested
            if cwd and time.monotonic() - self.workspace_requested_at < 10:
                try:
                    values = (await git_bytes(cwd, 'rev-parse', '--abbrev-ref', 'HEAD', '--absolute-git-dir', '--git-common-dir')).decode().splitlines()
                    branch, git_dir, common_dir = values
                    commit = (await git_bytes(cwd, "rev-parse", "--short", "HEAD")).decode().strip()
                    common = (Path(cwd) / common_dir).resolve()
                    self.workspace_git = {cwd: {"branch": None if branch == "HEAD" else branch,
                                                "commit": commit, "worktree": Path(git_dir).resolve() != common}}
                except (OSError, ValueError):
                    self.workspace_git = {cwd: {"unavailable": True}}
            if self.setup_requested and time.monotonic() - self.setup_requested[1] < 10:
                await self.refresh_setup_git(self.setup_requested[0])
            await asyncio.sleep(3)

    async def refresh_setup_git(self, root):
        detected = await asyncio.to_thread(discover_git, Path(root))
        profiles = self.state.data.setdefault("projectProfiles", {})
        profile = profiles.setdefault(root, {"path": root, "name": Path(root).name, "config": {}})
        if any(profile.get(key) != value for key, value in detected.items()):
            profile.update(detected)
            self.state.dirty = True

    async def monitor_quotas(self):
        while not self.stop.is_set():
            if self.state.connected and time.monotonic() >= self.quota_due:
                rpc = self.rpc
                try:
                    result = await rpc.call("account/rateLimits/read", {}, timeout=10)
                    if rpc is self.rpc and self.state.connected:
                        self.codex_quota = codex_quota(result)
                except (OSError, ValueError, TypeError, RpcError, asyncio.TimeoutError):
                    pass  # Optional metadata must never break the agent connection.
                self.quota_due = time.monotonic() + 60
            try:
                await asyncio.wait_for(self.stop.wait(), 5)
            except asyncio.TimeoutError:
                pass

    def skill_key(self, entity):
        return (entity.get("provider", "codex"), workspace_root(entity))

    async def refresh_skills(self, key):
        async with self.skill_locks.setdefault(key, asyncio.Lock()):
            previous = self.skill_catalogues.get(key, {})
            if time.monotonic() - previous.get("checkedAt", 0) < 10:
                return previous.get("items", [])
            try:
                items = await provider_catalogue(*key, rpc=self.rpc if self.state.connected else None)
                self.skill_catalogues[key] = {"items": items, "checkedAt": time.monotonic()}
            except (OSError, ValueError, RuntimeError, asyncio.TimeoutError):
                self.skill_catalogues[key] = {"items": [], "checkedAt": time.monotonic(),
                    "error": "Could not read skills from " + key[0] + ". Retrying automatically."}
            return self.skill_catalogues[key]["items"]

    async def monitor_skills(self):
        while not self.stop.is_set():
            if self.skills_requested:
                await self.refresh_skills(self.skills_requested)
            try:
                await asyncio.wait_for(self.stop.wait(), 3)
            except asyncio.TimeoutError:
                pass

    async def check_installation(self):
        self.installation = await asyncio.to_thread(local_report, self.command[0])

    async def maintain(self):
        while not self.stop.is_set():
            if self.state.dirty:
                self.state.save()
            # Keep an existing sleep assertion across a transient connection loss.
            active = any(self.owns_thread(t["id"]) and t.get("status", {}).get("type") == "active" for t in self.state.data["threads"].values())
            active = active and self.state.data["settings"].get("keepAwake", True)
            if sys.platform == "darwin":
                if active and (self.caffeine is None or self.caffeine.returncode is not None):
                    try:
                        self.caffeine = await asyncio.create_subprocess_exec("/usr/bin/caffeinate", "-i", "-w", str(os.getpid()))
                        self.sleep_error = None
                    except OSError as error:
                        self.sleep_error = str(error)
                elif not active and self.caffeine and self.caffeine.returncode is None:
                    self.caffeine.terminate()
                    await self.caffeine.wait()
                    self.caffeine = None
            await asyncio.sleep(1)

    async def watch_providers(self):
        while not self.stop.is_set():
            await self.owned_processes.refresh()
            await self.copilot_runtime.check_health()
            await self.opencode.check_health()
            self.reconcile_catalogs()
            await self.check_first_provider_event()
            await self.check_codex_tools()
            await asyncio.sleep(5)

    async def check_codex_tools(self):
        limit = max(1, float(self.state.data['settings'].get('providerToolTimeout', 300)))
        expired = {tid for (tid, _), started in self.tool_started.items() if time.monotonic() - started > limit}
        for tid in expired:
            t = self.state.data['threads'].get(tid, {})
            if any(r.get('params', {}).get('threadId') == tid for r in self.state.requests.values()):
                continue
            if t.get('turnId'):
                try:
                    await self.rpc.call('turn/interrupt', {'threadId': tid, 'turnId': t['turnId']}, timeout=5)
                except Exception:
                    await self.rpc.close()
                    for other in self.state.data['threads'].values():
                        if other.get('provider', 'codex') == 'codex' and other.get('turnId'):
                            self.state.event('turn/completed', {'threadId': other['id'],
                                'turn': {'id': other['turnId'], 'status': 'interrupted'}})
                t['activity'] = 'Tool timeout; cancellation requested, prompt not replayed'
                retain_latest_message(t, 'A tool timed out and the turn was interrupted.',
                                      'codex-timeout-' + str(t.get('turnId') or tid))
                self.state.dirty = True
            self.tool_started = {key: value for key, value in self.tool_started.items() if key[0] != tid}

    async def check_first_provider_event(self):
        now = time.time()
        for tid, thread in list(self.state.data["threads"].items()):
            watch = thread.get("firstProviderWatch")
            if not watch or not self.owns_thread(tid):
                continue
            turn_id = watch["turnId"]
            if thread.get("lastCompletedTurnId") == turn_id:
                if thread.get("lastTurnStatus") != "completed":
                    for client_id in watch["clientIds"]:
                        self.message_failure(thread, client_id, "Codex reported the turn ended during recovery. Review before retrying.")
                thread.pop("firstProviderWatch", None)
                self.state.dirty = True
                continue
            activity = thread.get("providerActivityAt") or 0
            deadline = max(watch["deadline"], activity + 600 if activity >= watch["startedAt"] else 0)
            if now < deadline or any(req.get("params", {}).get("threadId") == tid
                                     for req in self.state.requests.values()):
                continue
            if not watch.get("reported"):
                watch["reported"] = True
                reason = "Codex stopped reporting activity. Check the thread before retrying."
                for client_id in watch["clientIds"]:
                    self.message_failure(thread, client_id, reason)
                thread["activity"] = "No provider activity; checking whether the turn can be stopped"
                self.state.save()
            if not self.state.connected or thread.get("turnId") != turn_id or watch.get("cancelRequested"):
                continue
            watch["cancelRequested"] = True
            self.state.save()
            try:
                await self.rpc.call("turn/interrupt", {"threadId": tid, "turnId": turn_id}, timeout=5)
            except (RpcError, OSError, asyncio.TimeoutError):
                thread["activity"] = "Turn cancellation unconfirmed; inspect or interrupt before retrying"
            else:
                thread["activity"] = "Turn cancellation requested; review the retained message"
            self.state.save()

    async def monitor_processes(self):
        while not self.stop.is_set():
            if time.monotonic() - self.process_requested_at < 10:
                try:
                    self.process_inventory = await inventory({tid: t for tid, t in self.state.data["threads"].items() if self.owns_thread(tid)})
                except (OSError, asyncio.TimeoutError):
                    self.process_inventory = {"rows": [], "error": "Process inventory unavailable", "checkedAt": time.time()}
            await asyncio.sleep(5)

    def validate_model(self, model, effort):
        if not model:
            if effort:
                raise ValueError("Select a model before selecting its reasoning effort")
            return
        found = next((m for m in self.state.models if m["model"] == model), None)
        if not found:
            raise ValueError("Choose a model from /models")
        if effort and effort not in [e["reasoningEffort"] for e in found["supportedReasoningEfforts"]]:
            raise ValueError("This model does not advertise that reasoning effort")

    async def dispatch(self, req, *, resume_catalog=False):
        action = req.get("action")
        if action in ("select", "send", "rename", "archive", "read_archive", "restore", "interrupt", "remove", "prepare_review", "workspace_move", "continue_checkout") and not self.owns_thread(req.get("threadId")):
            raise ValueError("This session belongs to another application")
        if action == "diagnostics":
            self.installation = await asyncio.to_thread(local_report, self.command[0])
            return self.installation
        if action == "connections":
            return self.providers()
        if action == "verify_repository":
            t = self.state.data["threads"].get(req.get("threadId"), {})
            cwd = project_root(t) if t else req.get("path")
            if not cwd:
                raise ValueError("Choose a Git repository in Setup first")
            remote = (await git_bytes(cwd, "remote", "get-url", "origin")).decode().strip()
            parsed = urlparse(remote)
            host = self.state.data["settings"].get("copilotHost")
            if parsed.scheme != "https" or parsed.username or parsed.password or not parsed.hostname or "https://" + parsed.hostname != host:
                raise ValueError("Verification requires an HTTPS origin on the configured Copilot GitHub host")
            output = await git_bytes(cwd, "-c", "protocol.allow=never", "-c", "protocol.https.allow=always", "ls-remote", "--exit-code", remote, "HEAD")
            if not output.strip().endswith(b"HEAD"):
                raise ValueError("Remote HEAD was not readable")
            verification = {"host": host, "repository": parsed.path.lstrip("/").removesuffix(".git"), "checkedAt": time.time(), "method": "Git HTTPS", "readable": True}
            self.state.data["settings"]["repositoryVerification"] = verification
            self.state.save()
            return verification
        if action == "app_settings":
            patch = req.get("patch", {})
            if not patch or any(k not in ("mouseEnabled", "keepAwake") or type(v) is not bool for k, v in patch.items()):
                raise ValueError("Invalid application settings")
            self.state.data["settings"].update(patch)
            self.state.save()
            return patch
        if action == "copilot_host":
            if any(t.get("provider") == "copilot" and t.get("status", {}).get("type") == "active" for t in self.state.data["threads"].values()):
                raise ValueError("Wait until Copilot agents are ready before changing GitHub host")
            value = req.get("host", "")
            host = None if value is None or value.strip().lower() in ("", "auto") else normalize_host(value.strip())
            await self.copilot_runtime.reset()
            self.state.data["settings"]["copilotHost"] = host
            self.copilot.update("connecting")
            self.state.save()
            return {}
        if action == "snapshot":
            entity = next((self.state.data.get(bucket, {}).get(req.get("threadId")) for bucket in ("threads", "archived")
                           if self.state.data.get(bucket, {}).get(req.get("threadId"))), None)
            if entity and not self.owns_thread(entity["id"]):
                entity = None
            if entity:
                self.workspace_requested = workspace_root(entity)
                self.workspace_requested_at = time.monotonic()
            if req.get("view") == "setup" and entity:
                self.setup_requested = (project_root(entity), time.monotonic())
            if req.get("view") == "files" and entity:
                self.files_requested = (entity["id"], req.get("filesRoot"), time.monotonic(), req.get("filesScope", "working"))
            if req.get("view") == "processes":
                self.process_requested_at = time.monotonic()
            skill_key = self.skill_key(entity) if entity else None
            if skill_key:
                self.skills_requested = skill_key
            skill_info = self.skill_catalogues.get(skill_key, {})
            snapshot = self.state.snapshot()
            for bucket in ("threads", "archived"):
                snapshot[bucket] = {tid: t for tid, t in snapshot[bucket].items() if self.owns_thread(tid)}
            hidden = set(self.state.data["hidden"])
            snapshot["hiddenThreads"] = {tid: t for tid, t in snapshot["threads"].items() if tid in hidden}
            snapshot["threads"] = {tid: t for tid, t in snapshot["threads"].items() if tid not in hidden}
            for collection in ("threads", "archived", "hiddenThreads"):
                snapshot[collection] = {tid: {**t, "waitingAfterPlan": bool(plan_only_stop(t, t.get("items", [])))}
                                        for tid, t in snapshot[collection].items()}
            if not req.get("full"):
                include_files = not req.get("conditional") or req.get("view") == "files"
                for collection in ("threads", "archived", "hiddenThreads"):
                    snapshot[collection] = {tid: {**t, "items": t.get("items", []) if tid == req.get("threadId") else [],
                                                 "changedFiles": t.get("changedFiles", {}) if include_files and tid == req.get("threadId") else {}}
                                            for tid, t in snapshot[collection].items()}
            jobs = background_jobs(self.directory)
            for job in jobs:
                if job.get("threadId") == req.get("threadId") and job.get("status") in ("verified", "rolledBack", "failed"):
                    for collection in ("threads", "archived", "hiddenThreads"):
                        thread = snapshot[collection].get(job.get("threadId"))
                        if thread:
                            thread["items"] = [*thread.get("items", []), {
                                "id": "update-result-" + job["id"], "type": "appNotice",
                                "text": "Tyrell-uppdatering · " + job["phase"]}]
            providers = self.providers()
            return {**snapshot, "connected": providers["codex"]["connected"], "skills": skill_info.get("items", []), "skillsStatus": skill_info.get("error") or ("Ready" if "checkedAt" in skill_info else "Loading skills from provider…"), "skillsProvider": skill_key[0] if skill_key else None, "skillsCwd": skill_key[1] if skill_key else None, "apiVersion": 9, "appVersion": __version__, "installation": self.installation, "workspaceGit": self.workspace_git, "filesBrowser": self.files_browser if req.get("view") == "files" else None, "pid": os.getpid(), "providers": providers, "processInventory": self.process_inventory, "backgroundJobs": jobs,
                    "preventingSleep": bool(self.caffeine and self.caffeine.returncode is None), "sleepError": self.sleep_error, "backgroundErrors": dict(self.background_errors)}
        if action == "files_open":
            root = Path(req["path"]).expanduser().resolve(strict=True)
            if not root.is_dir():
                raise ValueError("Choose a folder")
            try:
                scope = req.get("scope", "working")
                if scope not in ("working", "branch"):
                    raise ValueError("Unknown files comparison scope")
                records = await workspace_changes(root, "HEAD" if scope == "working" else None)
                error = ("Showing the first 250 of %d changed files." % records.total) if records.truncated else ""
                base = records.base
                records = {path: record for path, record in records.items()
                           if Path(path).is_relative_to(root)}
            except (ValueError, OSError) as exc:
                base = None
                records, error = {}, "Git changes unavailable for this folder: " + str(exc)
            return {"root": str(root), "records": records, "error": error, "base": base, "scope": req.get("scope", "working")}
        if action == "setup_import":
            profile = await asyncio.to_thread(discover_project, req["path"])
            profiles = self.state.data.setdefault("projectProfiles", {})
            existing = profiles.get(profile["path"], {})
            for key in ("instructionConflicts", "wikiGuidance"):
                if key in existing:
                    profile[key] = existing[key]
            previous = existing.get("detectedConfig", {})
            profile["config"].update({key: value for key, value in existing.get("config", {}).items()
                                      if key not in previous or value != previous[key]})
            target = req.get("target")
            if target:
                entity = target_entity(self.state.data, target)
                if not entity:
                    raise ValueError("Select an existing agent")
                if isinstance(entity.get("status"), dict) and entity["status"].get("type") == "active":
                    raise ValueError("Wait until the agent is ready before changing its folder")
                worktree = entity.get("agentWorktree")
                if entity.get("projectRoot") and entity.get("projectRoot") != profile["path"]:
                    await self.move_workspace({"threadId": entity["id"], "mode": "repo", "path": profile["path"]})
                    worktree = None
                users = self.checkout_users(profile['path'], entity['id'])
                if not worktree and users:
                    raise ValueError('The current checkout is already assigned to: ' + ', '.join(users))
                entity["projectRoot"] = profile["path"]
                entity["setupCwd"] = worktree["cwd"] if worktree else profile["path"]
            profiles[profile["path"]] = profile
            self.state.data["setupRevision"] = self.state.data.get("setupRevision", 0) + 1
            self.state.save()
            return {"profile": profile, "target": req.get("target"), "revision": self.state.data["setupRevision"]}
        if action == "agent_setup":
            scope = req.get("scope")
            if scope == "defaults":
                owner = self.state.data["settings"]
            elif scope == "project":
                owner = self.state.data.get("projectProfiles", {}).get(req.get("path"))
            elif scope == "agent":
                owner = target_entity(self.state.data, req.get("target"))
            else:
                raise ValueError("Select a setup scope")
            if owner is None or (scope == "agent" and not owner):
                raise ValueError("Select an existing agent, task or project profile")
            key = "config" if scope == "project" else "agentConfig"
            patch = validate_patch(req.get("patch", {}))
            if owner.get("provider") in ("copilot", "opencode") and set(patch) & {"fileAccess", "approvalMode", "networkAccess", "effort", "tier"}:
                raise ValueError("This provider uses its own CLI permission policy and model defaults; Codex sandbox and speed settings do not apply")
            if scope == "agent" and owner.get("agentWorktree") and set(patch) & {"useWorktree", "baseBranch"}:
                raise ValueError("This agent already has a worktree. Create another agent to use a different base or workspace mode.")
            config = {} if req.get("reset") else {**owner.get(key, {}), **patch}
            # Validate against the effective model, then commit the entire edit atomically.
            from copy import deepcopy
            trial = deepcopy(self.state.data)
            trial_owner = (trial["settings"] if scope == "defaults" else
                           trial["projectProfiles"][req["path"]] if scope == "project" else target_entity(trial, req["target"]))
            trial_owner[key] = config
            if set(patch) & {"model", "effort", "tier"}:
                effective = effective_config(trial, req.get("target") if scope == "agent" else None,
                                             req.get("path") if scope == "project" else None, scope == "defaults")
                validate_engine(effective, self.models_for(owner), owner)
            live_access = (scope == "agent" and owner.get("provider") == "copilot"
                           and owner.get("id") in self.copilot_runtime.sessions
                           and ("copilotAccess" in patch or req.get("reset")))
            if live_access:
                await self.copilot_runtime.configure_access(owner, effective_config(trial, req["target"]))
            owner[key] = config
            if req.get("reset") and scope != "project":
                owner.pop("nextModel", None)
                owner.pop("nextEffort", None)
            self.state.data["setupRevision"] = self.state.data.get("setupRevision", 0) + 1
            self.state.save()
            if live_access and owner.get("reportedAccess", {}).get("copilotAccess") == "Autonomous":
                for pending in list(self.state.requests.values()):
                    if (pending.get("provider") == "copilot" and pending.get("permissionId")
                            and pending.get("params", {}).get("threadId") == owner["id"]):
                        try:
                            await self.copilot_runtime.respond(pending, {"decision": "accept"})
                        except ValueError:
                            pass  # The CLI may already have resolved the request after reconfiguration.
            return {"scope": scope, "target": req.get("target"), "path": req.get("path"),
                    "config": config, "reset": bool(req.get("reset")), "revision": self.state.data["setupRevision"]}
        if action == "remove":
            tid = req["threadId"]
            if tid not in self.state.data["threads"]:
                raise ValueError("Select an agent in the sidebar first")
            if tid not in self.state.data["hidden"]:
                self.state.data["hidden"].append(tid)
            self.selected.discard(tid)
            self.state.save()
            return {"threadId": tid}
        if action == "restore" and req["threadId"] in self.state.data["hidden"] and req["threadId"] not in self.state.data["archived"]:
            self.state.data["hidden"].remove(req["threadId"])
            self.state.save()
            return {"threadId": req["threadId"]}
        if action == "plan":
            title, prompt = req["title"].strip(), req["prompt"].strip()
            if not title or not prompt:
                raise ValueError("A title and prompt are required")
            repo = str(Path(req["repo"]).expanduser().resolve())
            if not Path(repo).is_dir():
                raise ValueError("Project directory does not exist")
            task = {"id": str(uuid.uuid4()), "title": title, "prompt": prompt, "repo": repo, "status": "planned"}
            self.state.data["tasks"].append(task)
            self.state.save()
            return task
        if action == "handoff":
            tid = req["threadId"]
            async with self.locks.setdefault(tid, asyncio.Lock()):
                source = self.state.data["threads"].get(tid)
                if not source or source.get("status", {}).get("type") == "active":
                    raise ValueError("Wait until the source agent is ready, or interrupt it before handing over")
                if source.get("provider", "codex") == "codex":
                    if not self.state.connected:
                        raise ValueError("Reconnect Codex so the source agent's status can be verified")
                    current = await self.rpc.call("thread/read", {"threadId": tid, "includeTurns": False})
                    if current["thread"].get("status", {}).get("type") == "active":
                        raise ValueError("The source agent is still active; wait or interrupt before handing over")
                provider = req.get("provider")
                if provider not in ("codex", "copilot", "opencode"):
                    raise ValueError("Choose a provider")
                model = req.get("model") or ""
                validate_engine({"model": model, "effort": "", "tier": ""}, self.models_for({"provider": provider}))
                if not self.providers()[provider].get("connected"):
                    raise ValueError("The target provider is not connected")
                # Create the catalog entry first so a partially prepared workspace
                # remains discoverable if preparation fails.
                result = await self.dispatch({"action": "create_agent", "name": req.get("name"), "provider": provider, "model": model})
                target = self.state.thread(result["threadId"])
                target.update(handoffPreparing=True, status={"type": "active"}, activity="Preparing handoff")
                try:
                    workspace, context, omitted = await prepare_handoff(source, self.directory)
                    target.update(agentWorktree=workspace, setupCwd=workspace["cwd"], cwd=workspace["cwd"],
                                  projectRoot=project_root(source), handoffFrom=tid, handoffContext=context,
                                  handoffOmitted=omitted, handoffPreparing=False, status={"type": "idle"}, activity="Handoff prepared; send a message to begin")
                    config = effective_config(self.state.data, "thread:" + tid)
                    config.update(model=model, effort="", tier="", fileAccess="Keep current", approvalMode="Keep current", copilotAccess="Ask", opencodeAccess="Ask")
                    target["agentConfig"] = config
                    source.setdefault("handoffs", []).append(target["id"])
                    self.state.save()
                    return dict(result, preview=context, omitted=omitted)
                except Exception:
                    target.update(handoffPreparing=False, status={"type": "idle"})
                    target["activity"] = "Handoff preparation failed; choose a folder or remove this empty agent"
                    self.state.save()
                    raise
        if action == "settings":
            target = self.state.thread(req["threadId"]) if req.get("threadId") else self.state.data["settings"]
            validate_engine({"model": req.get("model") or "", "effort": req.get("effort") or "", "tier": ""}, self.models_for(target), target)
            target["nextModel"], target["nextEffort"] = req.get("model"), req.get("effort")
            target.setdefault("agentConfig", {}).update(model=req.get("model") or "", effort=req.get("effort") or "", tier="")
            self.state.data["setupRevision"] = self.state.data.get("setupRevision", 0) + 1
            self.state.save()
            return {}
        tid = req.get("threadId")
        external_action = self.is_external(tid) or (action == "create_agent" and req.get("provider") in ("copilot", "opencode"))
        if action == "respond":
            pending = self.state.requests.get(str(req.get("requestId")))
            if pending and pending.get("provider") == "opencode":
                return await self.opencode.respond(pending, req["response"])
            if pending and pending.get("provider") == "copilot":
                return await self.copilot_runtime.respond(pending, req["response"])
        if action == "continue_checkout":
            return await self.move_workspace({**req, "mode": "local"})
        if action == "workspace_move":
            return await self.move_workspace(req)
        if action == "send":
            if req['threadId'] in self.state.data['archived']:
                raise ValueError('This chat is archived; restore it before sending')
            t = self.state.thread(req['threadId'])
            client_id = req.setdefault('clientId', str(uuid.uuid4()))
            receipt, duplicate = self.receive_message(t, req['text'], client_id,
                t.get('status', {}).get('type') == 'active')
            if duplicate and not (resume_catalog and receipt.get("delivery") == "waitingCatalog"):
                return {'clientId': client_id, 'deliveryState': receipt.get('delivery'),
                        'duplicate': True, 'startedTurn': False}
            reply = quick_reply(req['text'], {**t, 'backgroundJobs': background_jobs(self.directory)})
            if reply is not None:
                receipt['delivery'] = 'answered'
                t["receivedMessageIds"][client_id] = "answered"
                t.setdefault('items', []).append(
                    {'id': 'local-reply-' + client_id, 'type': 'appNotice', 'text': reply, 'local': True})
                self.state.save()
                return {'reply': reply, 'clientId': client_id, 'delivery': 'answered', 'startedTurn': False}
            t.pop("planContinuation", None)
            move = workspace_intent(req["text"])
            if move:
                try:
                    result = await self.move_workspace({**req, **move})
                except Exception:
                    self.message_failure(t, client_id, "Workspace change failed. Review the error before retrying.")
                    raise
                self.message_delivery(t, client_id, "answered")
                return {**result, "clientId": client_id, "deliveryState": "answered"}
            if not self.catalog_ready(t):
                receipt.update(delivery="waitingCatalog", intervention=req.get("intervention", False))
                if t.get("provider") == "copilot":
                    self.copilot.wake.set()
                elif t.get("provider", "codex") == "codex":
                    self.codex_wake.set()
                self.state.save()
                return {"clientId": client_id, "deliveryState": "waitingCatalog", "startedTurn": False}
            if resume_catalog:
                self.message_delivery(t, client_id, "steeringReceived" if t.get("status", {}).get("type") == "active" else "received")
        if external_action and action in ("rename", "archive", "restore", "read_archive", "interrupt"):
            async with self.locks.setdefault("catalog", asyncio.Lock()):
                async with self.locks.setdefault(tid, asyncio.Lock()):
                    collection = "archived" if tid in self.state.data["archived"] else "threads"
                    t = self.state.data[collection][tid]
                    if action == "rename":
                        name = req["name"].strip()
                        if not name or len(name) > 100 or not all(c.isprintable() for c in name):
                            raise ValueError("Enter a name of 1–100 characters")
                        t["name"] = name
                    elif action == "read_archive":
                        return t
                    elif action == "interrupt" and t.get("provider") == "opencode":
                        await self.opencode.interrupt(t)
                    elif action == "interrupt":
                        if tid not in self.copilot_runtime.sessions:
                            raise ValueError("No connected Copilot turn to interrupt")
                        await self.copilot_runtime.call("session.abort", {"sessionId": tid[8:]})
                        self.copilot_runtime.finish(tid, "interrupted")
                    else:
                        if t.get("status", {}).get("type") == "active":
                            raise ValueError("Interrupt this agent before archiving")
                        destination = "archived" if action == "archive" else "threads"
                        self.state.data[collection].pop(tid)
                        self.state.data[destination][tid] = t
                        self.selected.discard(tid)
                        if tid in self.state.data["hidden"]:
                            self.state.data["hidden"].remove(tid)
                    self.state.save()
                    return {"threadId": tid, "name": t.get("name")}
        if action == "archives" and not self.state.connected:
            return {"archived": {tid: t for tid, t in self.state.data["archived"].items() if self.owns_thread(tid)}}
        if not self.state.connected and not external_action:
            if action == "send":
                self.message_failure(self.state.thread(req["threadId"]), req["clientId"],
                                     "The provider was disconnected before processing began.")
            raise RpcError(self.state.error or "Codex is disconnected")
        if action in ("create_agent", "start") and req.get("provider", "codex") == "codex" and self.private_codex and not self.using_private:
            raise RpcError("Existing Codex agents must finish before creating a new isolated agent; their chat and approvals remain available")
        if action == "create_agent":
            name = req.get("name", "").strip()
            if not name or len(name) > 100 or not all(c.isprintable() for c in name):
                raise ValueError("Enter a name of 1–100 characters")
            model = req.get("model") or ""
            provider = req.get("provider", "codex")
            if provider not in ("codex", "copilot", "opencode"):
                raise ValueError("Choose Codex, Copilot or OpenCode")
            if provider in ("copilot", "opencode"):
                if not self.providers()[provider].get("connected"):
                    raise RpcError(provider + " is not connected")
                validate_engine({"model": model, "effort": "", "tier": ""}, self.models_for({"provider": provider}))
            else:
                self.validate_model(model or None, None)
            workspace = self.directory / "agents" / str(uuid.uuid4())
            workspace.mkdir(parents=True, mode=0o700)
            if provider in ("copilot", "opencode"):
                t = self.state.thread(provider + "-" + str(uuid.uuid4()))
                t.update(provider=provider, managed=True, name=name, cwd=str(workspace), model=model,
                         status={"type": "idle"}, agentConfig={"model": model}, inheritsSetupEngine=True)
                self.subscribed.add(t["id"])
                self.state.save()
                return {"threadId": t["id"], "thread": t}
            params = {"cwd": str(workspace), "sandbox": "workspace-write", "approvalPolicy": "on-request"}
            if model:
                params["model"] = model
            result = await self.rpc.call("thread/start", params)
            t = self.state.merge_thread(result["thread"])
            t.update(codexStorage="private" if self.using_private else "legacy", reportedAccess={"sandbox": result.get("sandbox"), "approvalPolicy": result.get("approvalPolicy")}, managed=True, name=name, model=result.get("model"), agentConfig={"model": model}, inheritsSetupEngine=True)
            self.subscribed.add(t["id"])
            self.state.save()
            await self.rpc.call("thread/name/set", {"threadId": t["id"], "name": name})
            return {"threadId": t["id"], "thread": t}
        if action == "rename":
            tid, name = req["threadId"], req["name"].strip()
            if not name or len(name) > 100 or any(not c.isprintable() for c in name):
                raise ValueError("Enter a name of 1–100 characters on a single line")
            async with self.locks.setdefault("catalog", asyncio.Lock()):
                collection = "archived" if tid in self.state.data["archived"] else "threads"
                if tid not in self.state.data[collection]:
                    raise ValueError("Select an agent first")
                await self.rpc.call("thread/name/set", {"threadId": tid, "name": name})
                self.state.data[collection][tid]["name"] = name
                self.state.save()
            return {"threadId": tid, "name": name}
        if action == "archives":
            async with self.locks.setdefault("catalog", asyncio.Lock()):
                return await self.archives()
        if action == "read_archive":
            result = await self.rpc.call("thread/read", {"threadId": req["threadId"], "includeTurns": True})
            return self.state.merge_thread(result["thread"], history=True, collection="archived")
        if action in ("archive", "restore"):
            tid = req["threadId"]
            async with self.locks.setdefault("catalog", asyncio.Lock()):
                async with self.locks.setdefault(tid, asyncio.Lock()):
                    if action == "archive":
                        result = await self.rpc.call("thread/read", {"threadId": tid, "includeTurns": False})
                        if result["thread"]["status"]["type"] == "active":
                            raise ValueError("The agent is working or waiting for input. Use /interrupt before archiving.")
                        saved = dict(self.state.data["threads"].get(tid, {}))
                        await self.rpc.call("thread/archive", {"threadId": tid})
                        if saved:
                            self.state.data["archived"][tid] = saved
                        self.state.merge_thread(result["thread"], collection="archived")
                        self.state.data["threads"].pop(tid, None)
                        self.selected.discard(tid)
                        self.subscribed.discard(tid)
                    else:
                        result = await self.rpc.call("thread/unarchive", {"threadId": tid})
                        old = self.state.data["archived"].pop(tid, None)
                        if old:
                            self.state.data["threads"][tid] = old
                        self.state.merge_thread(result["thread"])
                    if tid in self.state.data["hidden"]:
                        self.state.data["hidden"].remove(tid)
                    self.state.save()
                    return {"threadId": tid}
        if action == "select":
            tid = req["threadId"]
            self.selected.add(tid)
            if tid not in self.subscribed:
                await self.subscribe(tid)
            return {}
        if action == "start":
            task = next((t for t in self.state.data["tasks"] if t["id"] == req["taskId"]), None)
            if task is None:
                raise ValueError("Task not found")
            async with self.locks.setdefault(task["id"], asyncio.Lock()):
                if task["status"] not in ("planned", "setupFailed"):
                    raise ValueError("This task was already started; continue in its chat")
                task["status"] = "starting"
                self.state.save()
                try:
                    if not task.get("cwd"):
                        settings = effective_config(self.state.data, "task:" + task["id"])
                        use_worktree = req.get("workspace") == "worktree" or (req.get("workspace") is None and settings["useWorktree"])
                        if use_worktree:
                            task.update(await create_worktree(task["repo"], self.directory / "worktrees", task["id"], task["title"]))
                        else:
                            destination = Path(task["repo"]).expanduser().resolve()
                            users = self.checkout_users(destination)
                            if users:
                                raise ValueError("The current checkout is already assigned to: " + ", ".join(users))
                            task["cwd"] = str(destination)
                        self.state.save()
                    if not task.get("threadId"):
                        settings = effective_config(self.state.data, "task:" + task["id"])
                        params = {"cwd": task["cwd"], "sandbox": "workspace-write", "approvalPolicy": "on-request"}
                        validate_engine(settings, self.state.models)
                        if settings.get("model"):
                            params["model"] = settings["model"]
                        result = await self.rpc.call("thread/start", params)
                        t = self.state.merge_thread(result["thread"])
                        t.update(codexStorage="private" if self.using_private else "legacy", managed=True, name=task["title"], model=result.get("model"), reasoningEffort=result.get("reasoningEffort"))
                        t["nextModel"], t["nextEffort"] = settings.get("model"), settings.get("effort")
                        t["projectRoot"] = task["repo"]
                        t["inheritsSetupEngine"] = True
                        t["agentConfig"] = dict(task.get("agentConfig", {}), useWorktree=bool(task.get('baseCommit')))
                        t['setupCwd'] = task['cwd']
                        if task.get('baseCommit'):
                            t['agentWorktree'] = {key: task[key] for key in ('repo', 'cwd', 'branch', 'baseCommit')}
                            t['agentWorktree']['root'] = task['cwd']
                        task["threadId"] = t["id"]
                        self.subscribed.add(t["id"])
                        self.state.save()
                        await self.rpc.call("thread/name/set", {"threadId": t["id"], "name": task["title"]})
                    # Persist before sending: an uncertain network result must not trigger an automatic duplicate.
                    task["status"] = "running"
                    self.state.save()
                    await self.send_message(task["threadId"], task["prompt"])
                    return task
                except Exception as error:
                    task["status"] = "needsReview" if task.get("threadId") else "setupFailed"
                    task["error"] = str(error)
                    self.state.save()
                    raise
        if action == "prepare_review":
            tid = req["threadId"]
            async with self.locks.setdefault(tid, asyncio.Lock()):
                t = self.state.thread(tid)
                if t.get("status", {}).get("type") == "active":
                    raise ValueError("Wait until the agent is ready before preparing the review branch")
                worktree = t.get("agentWorktree")
                if not worktree:
                    raise ValueError("Send a task with Isolated worktree enabled first")
                config = effective_config(self.state.data, "thread:" + tid)
                name = config["reviewBranch"] or "review/agent-" + tid[-8:]
                await git("check-ref-format", "refs/heads/" + name)
                existing = await git("-C", worktree["repo"], "for-each-ref", "--format=%(refname)", "refs/heads/" + name)
                if existing:
                    raise ValueError("That local branch already exists. Choose another Local review branch name.")
                prompt = ("Prepare my completed work for local review. In your isolated worktree only, review the diff and commit the task's intended changes locally. "
                          "Do not include secrets or unrelated files. This explicitly authorizes those local commits. "
                          "Create the local branch " + json.dumps(name) + " at the resulting commit, leaving the worktree on detached HEAD. "
                          "Do not switch, modify, stash, commit or merge in my normal checkout. Do not push or open a PR. "
                          "If uncommitted work is unrelated or the intended result is unclear, explain before proceeding. "
                          "Report the actual branch, commit, worktree path, checks performed and remaining issues so I can check out the branch myself.")
                result = await self.send_message(tid, prompt)
                t["reviewBranchRequested"] = name
                self.state.save()
                return result
        if action == "send":
            async with self.locks.setdefault(req["threadId"], asyncio.Lock()):
                t = self.state.thread(req["threadId"])
                try:
                    result = await self.send_message(req["threadId"], req["text"], req["clientId"], req.get("intervention", False))
                except ProviderUnavailableBeforeSend as error:
                    if not resume_catalog:
                        receipt["intervention"] = req.get("intervention", False)
                        self.message_delivery(t, req["clientId"], "waitingCatalog")
                        if t.get("provider") == "copilot":
                            self.copilot.wake.set()
                        return {"clientId": req["clientId"], "deliveryState": "waitingCatalog", "startedTurn": False}
                    self.message_failure(t, req["clientId"], str(error))
                    raise
                except ValueError as error:
                    self.message_failure(t, req["clientId"], str(error))
                    raise
                except (Exception, asyncio.CancelledError):
                    self.message_failure(t, req["clientId"], "Delivery failed or was not confirmed by the provider.")
                    raise
                delivery = "steered" if receipt.get("delivery") == "steeringReceived" else "queued"
                self.message_delivery(t, req["clientId"], delivery)
                return {**result, "clientId": req["clientId"], "deliveryState": delivery}
        if action == "interrupt":
            tid = req["threadId"]
            t = self.state.thread(tid)
            if not t.get("turnId"):
                await self.subscribe(tid)
            if not t.get("turnId"):
                raise ValueError("No active turn to interrupt")
            return await self.rpc.call("turn/interrupt", {"threadId": tid, "turnId": t["turnId"]})
        if action == "respond":
            request = self.state.requests.get(str(req["requestId"]))
            if not request:
                raise ValueError("This request is no longer pending")
            await self.rpc.send({"id": request["id"], "result": req["response"]})
            self.state.requests.pop(str(request["id"]), None)
            return {}
        raise ValueError("Unknown action: " + str(action))

    async def send_message(self, tid, text, client_id=None, intervention=False):
        if self.state.data["threads"].get(tid, {}).get("workspaceMovePending"):
            raise ValueError("Workspace recovery is pending; reconnect before sending")
        if tid in self.state.data["archived"]:
            raise ValueError("This chat is archived. Use /restore before messaging the agent.")
        if not text.strip():
            raise ValueError("Message is empty")
        if not self.is_external(tid) and isinstance(self.rpc, Rpc) and not self.rpc.healthy:
            self.codex_wake.set()
            raise ProviderUnavailableBeforeSend("Codex runtime is unavailable; prompt has not been sent")
        if tid not in self.subscribed:
            self.observed.discard(tid)
            await self.subscribe(tid)
        t = self.state.thread(tid)
        if t.get("externalWriter"):
            raise ValueError("This agent is running in another client. Viewing is available here; send messages in its original client until that session releases control.")
        if t.get("handoffPreparing"):
            raise ValueError("Wait until the handoff workspace is ready")
        if t.get("canAcceptDirectInput") is False:
            raise ValueError("Codex does not allow direct input to this agent; use its parent chat")
        params = {"threadId": tid, "input": [{"type": "text", "text": text, "text_elements": []}]}
        config = self.reconcile_model(t)
        profile = self.state.data.get("projectProfiles", {}).get(project_root(t), {})
        worktree = t.get("agentWorktree")
        if config["useWorktree"] and profile.get("gitRoot") and not worktree and t.get("status", {}).get("type") != "active":
            validate_engine(config, self.models_for(t), t)
            relative = Path(profile["path"]).resolve().relative_to(Path(profile["gitRoot"]).resolve())
            base_commit = await git("-C", profile["gitRoot"], "rev-parse", "--verify", "--end-of-options", (config["baseBranch"] or "HEAD") + "^{commit}")
            if relative != Path("."):
                kind = await git("-C", profile["gitRoot"], "cat-file", "-t", base_commit + ":" + relative.as_posix())
                if kind != "tree":
                    raise ValueError("The selected folder does not exist as a directory on that base branch")
            worktree = await create_worktree(profile["gitRoot"], self.directory / "worktrees", str(uuid.uuid4()),
                                            t.get("name") or "agent", base_commit, detached=True)
            worktree["root"] = worktree["cwd"]
            subdirectory = Path(worktree["cwd"]) / relative
            if subdirectory.is_dir():
                worktree["cwd"] = str(subdirectory)
            t["agentWorktree"] = worktree
            t["setupCwd"] = worktree["cwd"]
            self.state.save()
        if worktree:
            # An existing worktree remains the working location even if defaults change.
            t["setupCwd"] = worktree["cwd"]
        developer_port = config["devPort"]
        excluded = {int(v) for p in self.state.data.get("projectProfiles", {}).values()
                    for v in (p.get("config", {}).get("devPort"), p.get("config", {}).get("testPort")) if v and str(v).isdigit()}
        excluded.update(int(v) for v in (config["devPort"], config["testPort"]) if v)
        for entity in list(self.state.data["threads"].values()) + list(self.state.data["archived"].values()):
            excluded.update(entity[key] for key in ("agentPort", "agentTestPort") if entity.get(key))
        for key in ("agentPort", "agentTestPort"):
            if not t.get(key):
                t[key] = choose_port(excluded)
                excluded.add(t[key])
        if config["processes"] == "Own isolated server" and config["environment"] == "Local":
            config = dict(config, testPort=str(t["agentTestPort"]),
                          baseUrl=("https" if config["baseUrl"].startswith("https:") else "http") + "://localhost:" + str(t["agentPort"]))
        params["additionalContext"] = {
            "current-message": {"kind": "application", "value": CURRENT_MESSAGE},
            "dashboard-progress": {"kind": "application", "value": PROGRESS_CONTEXT},
            "dashboard-setup": {"kind": "application", "value": instruction_text(config)},
        }
        skill_context = skill_instructions(await self.refresh_skills(self.skill_key(t)))
        if skill_context:
            params["additionalContext"]["dashboard-skills"] = {"kind": "application", "value": skill_context}
        params["additionalContext"]["dashboard-ports"] = {"kind": "application", "value":
            "If you are authorized to start your own server, use agent dev port " + str(t["agentPort"]) +
            " or agent test port " + str(t["agentTestPort"]) + ". The developer's configured port " + (developer_port or "(project default)") +
            " is not for agent-owned servers. Inspect package scripts and override their port using the tool's supported option or environment variable. "
            "Do not launch an unmodified script that uses the developer port. Check the port is still free immediately before starting; this is an assignment, not a socket reservation. "
            "If occupied by an unrelated process, do not stop it or silently fall back to the developer port. Report the conflict. "
            "This does not authorize starting servers when Setup or the user forbids it. Run only in your worktree and report your PID and actual URL."}
        if worktree:
            params["additionalContext"]["dashboard-worktree"] = {"kind": "application", "value":
                "Work only in the isolated Git worktree at " + json.dumps(worktree["cwd"]) + ". "
                "The normal checkout is " + json.dumps(worktree["repo"]) + "; do not modify it or switch its branch. "
                "Run installations and checks only in your worktree. It starts from committed base " + worktree["baseCommit"] + ". "
                "Do not copy uncommitted code changes from the normal checkout. Read applicable AGENTS.md and AGENTS.override.md. "
                "Imported guidance is relative to " + json.dumps(project_root(t)) + "; read its instruction files read-only if absent from the worktree. "
                "Never transfer, merge or push work automatically. Report the worktree path and actual branch or commit at completion. "
                "Keep work uncommitted unless explicitly authorized to commit, including a Prepare local branch request. "
                "To honor an explicit workspace or repository switch, Tyrell must verify and bind the destination. "
                "Continue modifying only this workspace until Tyrell confirms the switch."}
        if t.get("workspaceRevision") and t.get("setupCwd"):
            params["additionalContext"]["dashboard-workspace"] = {"kind": "application", "value":
                "Tyrell verified and applied an explicit workspace switch. The current authorized workspace is "
                + json.dumps(t["setupCwd"]) + ". This supersedes previous workspace locations. "
                "Keep file changes inside this workspace. Prior work remains at its original location unless explicitly transferred."}
        if t.get("handoffContext"):
            params["additionalContext"]["dashboard-handoff"] = {"kind": "application", "value": t["handoffContext"]}
        if intervention:
            params["additionalContext"]["dashboard-intervention"] = {"kind": "application", "value": INTERVENTION_CONTEXT}
        conflicts = guidance_conflicts(self.state.data.get("projectProfiles", {}).get(project_root(t), {}), config)
        if conflicts:
            params["additionalContext"]["dashboard-setup"]["value"] += "\n\n## Instruction conflicts\n" + "\n".join("- " + c for c in conflicts)
        if t.get("provider") == "opencode":
            validate_engine(config, self.models_for(t))
            return await self.opencode.message(t, text, config, params["additionalContext"], client_id)
        if t.get("provider") == "copilot":
            validate_engine(config, self.models_for(t), t)
            return await self.copilot_runtime.message(t, text, config, params["additionalContext"], client_id)
        if client_id:
            params["clientUserMessageId"] = client_id
        if t.get("status", {}).get("type") == "active":
            if not t.get("turnId"):
                await self.subscribe(tid)
            if not t.get("turnId"):
                raise ValueError("Active turn is not available yet; refresh before sending")
            watch = t.get("firstProviderWatch")
            if watch and watch.get("turnId") == t["turnId"]:
                if watch.get("reported"):
                    raise ValueError("The previous turn has no provider activity. Check or interrupt it before retrying.")
                if client_id and client_id not in watch["clientIds"]:
                    watch["clientIds"].append(client_id)
                    self.state.save()
            params["expectedTurnId"] = t["turnId"]
            result = await self.rpc.call("turn/steer", params)
        else:
            if t.get("setupCwd"):
                params["cwd"] = t["setupCwd"]
                params["runtimeWorkspaceRoots"] = [t["setupCwd"]]
            access = config["fileAccess"]
            if access != "Keep current":
                policy = {"type": {"Read only": "readOnly", "Workspace": "workspaceWrite", "Full access": "dangerFullAccess"}[access]}
                if access != "Full access":
                    policy["networkAccess"] = config["networkAccess"]
                if access == "Workspace":
                    policy["writableRoots"] = [t.get("setupCwd") or t["cwd"]]
                params["sandboxPolicy"] = policy
            if config["approvalMode"] != "Keep current":
                params["approvalPolicy"] = {"On request": "on-request", "Untrusted": "untrusted", "Never": "never"}[config["approvalMode"]]
            validate_engine(config, self.models_for(t), t)
            if config["model"]:
                params["model"] = config["model"]
                params["effort"] = config["effort"] or model_info(config, self.state.models, t).get("defaultReasoningEffort")
            elif config["effort"]:
                params["effort"] = config["effort"]
            if config["tier"]:
                params["serviceTier"] = None if config["tier"] == "default" else config["tier"]
            started_at = time.time()
            result = await self.rpc.call("turn/start", params)
            if params.get("cwd"):
                t["cwd"] = params["cwd"]
            reported = t.setdefault("reportedAccess", {})
            if "sandboxPolicy" in params:
                reported["sandbox"] = params["sandboxPolicy"]
            if "approvalPolicy" in params:
                reported["approvalPolicy"] = params["approvalPolicy"]
            t["lastRequestedAccess"] = {"files": config["fileAccess"], "approvals": config["approvalMode"], "network": config["networkAccess"]}
            # Notifications can arrive before the response. Never overwrite a completed turn.
            turn = result.get("turn", {})
            if client_id and turn.get("id") and t.get("lastCompletedTurnId") == turn["id"]:
                if t.get("lastTurnStatus") != "completed" or (t.get("lastProviderReplyAt") or 0) < started_at:
                    self.message_failure(t, client_id, "Codex ended the turn before confirming a reply. Review before retrying.")
            elif turn.get("status") == "inProgress":
                t["firstProviderWatch"] = {"turnId": turn["id"], "startedAt": started_at,
                    "deadline": started_at + 60, "clientIds": [client_id] if client_id else [],
                    "answered": (t.get("lastProviderReplyAt") or 0) >= started_at}
                t["turnId"] = turn["id"]
                if t.get("status", {}).get("type") != "active":
                    t.update(status={"type": "active", "activeFlags": []}, startedAt=turn.get("startedAt") or time.time())
        self.state.save()
        return result

    def snapshot_frame(self, request, snapshot):
        """Do not encode or transmit an unchanged negotiated snapshot again."""
        key = tuple(request.get(field) for field in ("threadId", "view", "filesRoot", "filesScope"))
        if any(value is not None and not isinstance(value, str) for value in key):
            raise ValueError("Invalid snapshot selection")
        previous = self.snapshot_frames.get(key)
        if previous is not None:
            old, token, frame = previous
            if old == snapshot:
                self.snapshot_frames.move_to_end(key)
                if request.get("snapshotVersion") == token:
                    return b'{"result":{"notModified":true}}\n'
                return frame
        token = uuid.uuid4().hex
        frame = (json.dumps({"result": {**snapshot, "snapshotVersion": token}}, ensure_ascii=False) + "\n").encode()
        if len(frame) <= 2 * 1024 * 1024:
            # Keep an independent comparison value: State mutates nested dicts in place.
            old = json.loads(frame)["result"]
            old.pop("snapshotVersion")
            self.snapshot_frames[key] = (old, token, frame)
            self.snapshot_frames.move_to_end(key)
            while len(self.snapshot_frames) > 4:
                self.snapshot_frames.popitem(last=False)
        else:
            self.snapshot_frames.pop(key, None)
        return frame

    async def client(self, reader, writer):
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    request = json.loads(line)
                    result = await self.dispatch(request)
                    response = {"result": result}
                    frame = (self.snapshot_frame(request, result)
                             if request.get("action") == "snapshot" and request.get("conditional") and not request.get("full")
                             else (json.dumps(response, ensure_ascii=False) + "\n").encode())
                except Exception as error:
                    frame = (json.dumps({"error": str(error)}, ensure_ascii=False) + "\n").encode()
                writer.write(frame)
                await writer.drain()
        except (OSError, ValueError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def supervise(self, name, factory, once=False):
        """Restart infrastructure loops, never replay user commands or agent turns."""
        failures = 0
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                await factory()
                if once or self.stop.is_set():
                    return
                raise RuntimeError("Background task exited unexpectedly")
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # Exception messages can contain provider credentials; expose only the type.
                failures = 1 if time.monotonic() - started > 60 else failures + 1
                message = type(error).__name__ + ("; retrying automatically" if failures < 3 else "; restart limit reached")
                self.background_errors[name] = message
                print(name + ": " + message, file=sys.stderr, flush=True)
                if name == "Codex connection":
                    self.state.connected = False
                    self.state.error = "Codex connection stopped; retrying automatically"
                if failures >= 3:
                    return
            try:
                await asyncio.wait_for(self.stop.wait(), 3)
            except asyncio.TimeoutError:
                pass

    async def run(self):
        self.stop = asyncio.Event()
        os.umask(0o077)
        lock = (self.directory / "service.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        await self.owned_processes.recover()
        socket_path = self.directory / "service.sock"
        if socket_path.exists():
            socket_path.unlink()
        for t in self.state.data["threads"].values():
            if recover_messages_after_restart(t):
                self.state.dirty = True
            if t.get("handoffPreparing"):
                t.update(handoffPreparing=False, status={"type": "idle"}, activity="Handoff preparation was interrupted; inspect the workspace before continuing")
            if t.get("provider") in ("copilot", "opencode") and t.get("status", {}).get("type") == "active":
                retain_latest_message(t, "Service restarted before the provider confirmed completion.",
                                      "restart-turn-" + str(t.get("turnId") or t["id"]))
                self.state.event("turn/completed", {"threadId": t["id"], "turn": {"id": t.get("turnId") or str(uuid.uuid4()), "status": "interrupted"}})
                t["activity"] = "Service restarted; send a message to resume"
        for task in self.state.data["tasks"]:
            if task["status"] == "starting":
                task["status"] = "needsReview"
                task["error"] = "Service stopped during setup; inspect the worktree before retrying"
        server = await asyncio.start_unix_server(self.client, str(socket_path), limit=32 * 1024 * 1024)
        (self.directory / "service.pid").write_text(str(os.getpid()))
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stop.set)
        loops = {
            "Quota discovery": self.monitor_quotas,
            "Skills discovery": self.monitor_skills,
            "Codex connection": self.connection_loop,
            "State maintenance": self.maintain,
            "Provider watchdog": self.watch_providers,
            "Queued messages": self.monitor_catalog_queue,
            "Processes": self.monitor_processes,
            "Workspace": self.monitor_workspace,
            "Files": self.monitor_files,
            "OpenCode connection": lambda: self.opencode.run(self.stop),
            "Copilot connection": lambda: self.copilot.run_runtime(self.stop, self.copilot_runtime),
        }
        jobs = [asyncio.create_task(self.supervise("CLI detection", self.check_installation, once=True))]
        jobs.extend(asyncio.create_task(self.supervise(name, factory)) for name, factory in loops.items())
        try:
            await self.stop.wait()
        finally:
            server.close()
            await server.wait_closed()
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            await self.copilot_runtime.close()
            await self.opencode.close()
            if self.rpc:
                await self.rpc.close()
            if self.caffeine and self.caffeine.returncode is None:
                self.caffeine.terminate()
                await self.caffeine.wait()
            self.state.save()
            socket_path.unlink(missing_ok=True)
            (self.directory / "service.pid").unlink(missing_ok=True)
            lock.close()
