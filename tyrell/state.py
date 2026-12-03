import json
import os
import time
from pathlib import Path

from .progress import message_plan, parse_estimate, plan_continuation, plan_only_stop
from .files_view import record_changes


def item_text(item):
    kind = item.get("type", "")
    if kind == "userMessage":
        return "\n".join(c.get("text", "") for c in item.get("content", [])) or item.get('text', '')
    if kind in ("agentMessage", "plan"):
        return item.get("text", "")
    if kind == "reasoning":
        return "\n".join(item.get("summary", []))
    if kind == "commandExecution":
        return "$ " + item.get("command", "") + ("\n" + item["aggregatedOutput"] if item.get("aggregatedOutput") else "")
    if kind == "fileChange":
        return "Files: " + ", ".join(c.get("path", "") for c in item.get("changes", []))
    if kind in ("mcpToolCall", "dynamicToolCall", "collabAgentToolCall"):
        return item.get("tool", kind) + " · " + item.get("status", "") + ("\n" + item["output"] if item.get("output") else "")
    if kind == "webSearch":
        return "Search: " + item.get("query", "")
    return ""


def status_label(thread, connected=True, now=None):
    if not connected:
        return "offline"
    flags = thread.get("status", {}).get("activeFlags", [])
    if "waitingOnApproval" in flags:
        return "approval"
    if "waitingOnUserInput" in flags:
        return "question"
    kind = thread.get("status", {}).get("type", "notLoaded")
    if kind == "active":
        last = thread.get("lastActivity")
        if last and (now or time.time()) - last > 120:
            return "quiet (active)"
        return "working"
    if kind == "idle" and (thread.get("waitingAfterPlan") or plan_only_stop(thread, thread.get("items", []))):
        return "paused"
    return {"notLoaded": "saved", "idle": "idle", "systemError": "error"}.get(kind, kind)


def plan_progress(thread):
    steps = thread.get("plan", [])
    return sum(step.get("status") == "completed" for step in steps), len(steps)


def status_explanation(thread, background_jobs=()):
    """Keep transport turns, durable task progress and background jobs distinct."""
    jobs = [job for job in background_jobs if job.get("status") in ("waiting", "running", "failed", "rolledBack")]
    if jobs:
        job = max(jobs, key=lambda value: value.get("updatedAt", 0))
        label = {"waiting": "Background update waiting", "running": "Background update running",
                 "failed": "Background update failed", "rolledBack": "Background update rollback verified"}[job["status"]]
        detail = job.get("phase") or job.get("detail")
        return label + (" · " + detail if detail else "")
    done, total = plan_progress(thread)
    task = ("Task complete" if total and done == total else "Task incomplete") + (" · Plan %d/%d" % (done, total) if total else "")
    turn = thread.get("lastTurnStatus")
    return task + ((" · Last turn " + turn) if turn else "")


def background_jobs(directory):
    path = Path(directory) / "background-jobs.json"
    try:
        if path.stat().st_size > 256 * 1024:
            return []
        values = json.loads(path.read_text())
    except (OSError, ValueError, TypeError):
        return []
    result = []
    for value in values if isinstance(values, list) else []:
        if isinstance(value, dict) and value.get("status") in ("waiting", "running", "failed", "rolledBack", "verified"):
            result.append({key: value.get(key) for key in ("id", "type", "status", "phase", "detail", "updatedAt", "threadId") if value.get(key) is not None})
    return result


def trim_items(items):
    protected = ("waitingCatalog", "received", "steeringReceived", "retryable")
    return [item for index, item in enumerate(items)
            if index >= len(items) - 250 or item.get("delivery") in protected]


def retain_latest_message(thread, reason, key, client_id=None):
    message = next((item for item in reversed(thread.get("items", []))
                    if item.get("type") == "userMessage" and item.get("delivery") != "answered"
                    and (client_id is None or item.get("clientId") == client_id)), None)
    if message:
        message["delivery"] = "retryable"
        if message.get("clientId"):
            thread.setdefault("receivedMessageIds", {})[message["clientId"]] = "retryable"
    notice_id = "message-status-" + str(key)
    if not any(item.get("id") == notice_id for item in thread.get("items", [])):
        message_id = str((message or {}).get("clientId") or (message or {}).get("id") or "unknown")
        thread.setdefault("items", []).append({"id": notice_id, "type": "appNotice", "local": True,
            "text": "Message " + message_id + " was retained for retry or manual handling. " + reason})
    return message


def recover_messages_after_restart(thread):
    uncertain = [item for item in thread.get("items", []) if item.get("delivery") in
                 ("received", "steeringReceived", "sending")]
    for item in uncertain:
        client_id = item.get("clientId")
        retain_latest_message(thread, "The service restarted before delivery was confirmed; inspect before retrying.",
                              "restart-" + str(client_id or item.get("id")), client_id)
    return len(uncertain)


class State:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.directory / "state.json"
        self.data = {"version": 1, "threads": {}, "archived": {}, "hidden": [], "tasks": [], "settings": {}}
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text()))
        self.connected = False
        self.error = "Connecting to Codex…"
        self.models = []
        self.requests = {}
        self.dirty = False

    def save(self):
        temporary = self.path.with_suffix(".tmp")
        with temporary.open("w") as f:
            os.chmod(temporary, 0o600)
            json.dump(self.data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        temporary.replace(self.path)
        self.dirty = False

    def thread(self, tid, collection="threads"):
        return self.data[collection].setdefault(tid, {
            "id": tid, "name": tid[:8], "items": [], "plan": [],
            "status": {"type": "notLoaded"}, "lastActivity": None,
        })

    def merge_thread(self, info, history=False, collection="threads"):
        previous = self.data[collection].get(info["id"])
        before = previous.copy() if previous is not None and not history else None
        t = self.thread(info["id"], collection)
        old_status = t.get("status", {}).get("type")
        for key in ("cwd", "model", "reasoningEffort", "status", "updatedAt", "createdAt", "canAcceptDirectInput", "parentThreadId"):
            if key in info:
                t[key] = info[key]
        t["name"] = info.get("name") or info.get("agentNickname") or info.get("preview", "")[:90] or t["name"]
        if info.get("updatedAt"):
            t["lastActivity"] = max(t.get("lastActivity") or 0, info["updatedAt"])
        if history:
            local_items = [i for i in t.get('items', []) if i.get('local')]
            turns = info.get("turns", [])
            if turns and t.get("planTurnId") != turns[-1]["id"]:
                t.update(plan=[], planExplanation=None, planSource=None, estimate=None)
            t["items"] = []
            if t.get("filesSource") != "git":
                t["changedFiles"] = {}
            for turn in info.get("turns", []):
                for item in turn.get("items", []):
                    self.put_item(t, item, read_plan=turn is turns[-1], historical=True)
                if turn is turns[-1] and t.get("planSource") == "message":
                    t["planTurnId"] = turn["id"]
                if turn.get("status") == "inProgress":
                    t["turnId"] = turn["id"]
                    t["startedAt"] = turn.get("startedAt") or t.get("startedAt") or time.time()
                else:
                    t["lastTurnStatus"] = turn.get("status")
                    t["lastCompletedTurnId"] = turn.get("id")
                    t["durationMs"] = turn.get("durationMs")
            ids = {item["id"]: item for item in t["items"]}
            clients = {item["clientId"]: item for item in t["items"] if item.get("clientId")}
            for item in local_items:
                echo = clients.get(item.get("clientId")) or ids.get(item["id"])
                if echo is None:
                    t["items"].append(item)
                elif item.get("clientId"):
                    echo.update({key: item[key] for key in ("delivery", "local", "receivedAt") if key in item})
        if t.get("status", {}).get("type") != "active":
            t["turnId"] = None
            if old_status == "active":
                t["endedAt"] = time.time()
        if before is None or t != before:
            self.dirty = True
        return t

    def put_item(self, thread, item, read_plan=True, historical=False):
        if item.get("type") == "fileChange":
            record_changes(thread, item)
        text = item_text(item)
        if read_plan and item.get("type") == "agentMessage" and (not historical or thread.get("planSource") != "native"):
            parsed = message_plan(text)
            if parsed:
                thread.update(plan=parsed[0], estimate=None if historical else parsed[1], planSource="message",
                              planTurnId=thread.get("turnId"))
        if not text and item.get("type") not in ("agentMessage", "reasoning"):
            return
        value = {"id": item.get("id"), "type": item.get("type"), "text": text[-30000:]}
        for field in ('status', 'delivery', 'local'):
            if field in item:
                value[field] = item[field]
        if item.get("clientId"):
            value["clientId"] = item["clientId"]
        items = thread.setdefault("items", [])
        for i, old in enumerate(items):
            same_client = value.get("clientId") and old.get("clientId") == value["clientId"]
            if old["id"] == value["id"] or same_client:
                for field in ("delivery", "local", "receivedAt"):
                    if field in old and field not in value:
                        value[field] = old[field]
                items[i] = value
                break
        else:
            items.append(value)
        thread["items"] = trim_items(items)

    def event(self, method, p):
        if method == "thread/started":
            self.merge_thread(p["thread"])
            return
        tid = p.get("threadId")
        if not tid:
            return
        if method == "thread/archived":
            t = self.data["threads"].pop(tid, None)
            if t:
                self.data["archived"][tid] = t
            self.dirty = True
            return
        if method == "thread/unarchived":
            t = self.data["archived"].pop(tid, None)
            if t:
                self.data["threads"][tid] = t
            self.dirty = True
            return
        if method == "thread/deleted":
            self.data["threads"].pop(tid, None)
            self.data["archived"].pop(tid, None)
            self.dirty = True
            return
        if tid in self.data["archived"]:
            return
        t = self.thread(tid)
        self.dirty = True
        if method == "thread/status/changed":
            t["status"] = p["status"]
            if p["status"]["type"] != "active":
                t["turnId"] = None
            return
        if method == "serverRequest/resolved":
            self.requests.pop(str(p["requestId"]), None)
            return
        if method == "thread/name/updated":
            t["name"] = p.get("threadName") or p.get("name") or t["name"]
            return
        if method == "thread/settings/updated":
            settings = p.get("threadSettings", {})
            for key in ("model", "reasoningEffort"):
                if key in settings:
                    t[key] = settings[key]
            return
        if method == "turn/started":
            turn = p["turn"]
            t.update(turnId=turn["id"], startedAt=turn.get("startedAt") or time.time(), endedAt=None,
                     status={"type": "active", "activeFlags": []}, activity="Working",
                     lastTurnStatus=None, plan=[], planTurnId=turn["id"],
                     planExplanation=None, planSource=None, estimate=None)
        elif method == "turn/completed":
            turn = p["turn"]
            if t.get("lastCompletedTurnId") == turn["id"]:
                return
            t.update(turnId=None, endedAt=turn.get("completedAt") or time.time(),
                     durationMs=turn.get("durationMs"), lastTurnStatus=turn["status"],
                     lastCompletedTurnId=turn["id"],
                     status={"type": "systemError" if turn["status"] == "failed" else "idle"},
                     activity=turn["status"])
            if turn.get("error"):
                t["activity"] = turn["error"].get("message", "Turn failed")
            continuation = plan_continuation(t, t.get("items", []))
            if continuation:
                t["planContinuation"] = continuation
            t['planOutcome'] = turn['status']
            for step in t.get('plan', []):
                if step.get('status') in ('inProgress', 'in_progress'):
                    step['status'] = 'pending'
                    step['lastOutcome'] = turn['status']
            for item in t.get('items', []):
                if item.get('status') in ('running', 'inProgress', 'in_progress'):
                    item['status'] = 'interrupted' if turn['status'] != 'completed' else 'completed'
            for key in list(self.requests):
                if self.requests[key]["params"].get("threadId") == tid:
                    del self.requests[key]
            for task in self.data["tasks"]:
                if task.get("threadId") == tid and task["status"] == "running":
                    task["status"] = {"completed": "completed", "failed": "failed", "interrupted": "interrupted"}.get(turn["status"], "interrupted")
        elif method == "turn/plan/updated":
            t.pop('planOutcome', None)
            t["plan"] = [{**step, "status": "inProgress" if step.get("status") == "in_progress" else step.get("status", "pending")} for step in p["plan"]]
            t["planSource"] = "native"
            t["planTurnId"] = p.get("turnId") or t.get("turnId")
            t["planExplanation"] = p.get("explanation")
            t["estimate"] = parse_estimate(p.get("explanation"))
        elif method in ("item/started", "item/completed"):
            self.put_item(t, p["item"])
            t["activity"] = (item_text(p["item"]).split("\n")[0] or p["item"].get("type", "Working"))[:160]
        elif method in ("item/agentMessage/delta", "item/reasoning/summaryTextDelta", "item/plan/delta", "item/commandExecution/outputDelta"):
            iid = p["itemId"]
            item = next((i for i in reversed(t["items"]) if i["id"] == iid), None)
            if item is None:
                item = {"id": iid, "type": "agentMessage" if "agentMessage" in method else "reasoning", "text": ""}
                t["items"].append(item)
            item["text"] = (item["text"] + p.get("delta", ""))[-30000:]
            t["activity"] = "Responding" if "agentMessage" in method else "Working"
        elif method == "error":
            t["activity"] = p.get("error", {}).get("message", "Codex error")
        else:
            return
        t["lastActivity"] = time.time()

    def snapshot(self):
        return {**self.data, "connected": self.connected, "error": self.error,
                "models": self.models, "requests": list(self.requests.values())}
