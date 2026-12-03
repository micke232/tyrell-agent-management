#!/usr/bin/env python3
"""Install a verified local wheel after Tyrell becomes idle, with full rollback."""
import argparse
import fcntl
import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path


LABEL = "com.tyrell.transactional-update"


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(value, handle, ensure_ascii=False)
            handle.flush(); os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def rpc(root, action="snapshot", *, timeout=10, **params):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(root / "service.sock"))
        client.sendall((json.dumps({"action": action, "full": True, **params}) + "\n").encode())
        response = json.loads(client.makefile("rb").readline())
    if "error" in response:
        raise RuntimeError(response["error"])
    return response["result"]


def safe_snapshot(data):
    threads = {key: value for bucket in ("threads", "hiddenThreads", "archived")
               for key, value in data.get(bucket, {}).items()}
    return {
        "threadIds": sorted(threads),
        "agents": {key: {"name": value.get("name"), "plan": value.get("plan"),
            "cwd": value.get("cwd"), "setupCwd": value.get("setupCwd"),
            "agentWorktree": value.get("agentWorktree"),
            "historyIds": sorted(item["id"] for item in value.get("items", []) if item.get("id")),
            "localHistoryIds": sorted(item["id"] for item in value.get("items", [])
                                      if item.get("id") and item.get("local"))}
            for key, value in threads.items()},
        "taskCount": len(data.get("tasks", [])),
        "providers": {key: bool(value.get("connected")) for key, value in data.get("providers", {}).items()},
    }


class Update:
    def __init__(self, wheel, root, runtime, launcher, max_polls=1800):
        self.wheel, self.root, self.runtime = map(Path, (wheel, root, runtime))
        self.launcher = Path(launcher)
        self.max_polls = max_polls
        self.jobs = self.root / "background-jobs.json"
        self.backup = None
        self.report_thread = None
        self.baseline = None
        self.backup_ready = False
        self.service_stopped = False
        self.previous_pid = None
        self.live_turns = False

    def phase(self, status, phase):
        try:
            values = json.loads(self.jobs.read_text())
        except (OSError, ValueError):
            values = []
        values = [value for value in values if isinstance(value, dict) and value.get("id") != "tyrell-local-update"]
        values.append({"id": "tyrell-local-update", "type": "update", "status": status,
                       "threadId": self.report_thread,
                       "phase": phase, "updatedAt": time.time()})
        atomic_json(self.jobs, values)

    def command(self, *args, check=True):
        return subprocess.run([str(value) for value in args], check=check, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)

    def validate(self):
        for path in (self.wheel, self.runtime / "bin/python", self.runtime / "bin/pip", self.launcher):
            if not path.exists():
                raise RuntimeError("Missing update prerequisite: " + str(path))
        self.command(self.runtime / "bin/python", "-m", "zipfile", "-t", self.wheel)
        self.wheel_digest = hashlib.sha256(self.wheel.read_bytes()).digest()
        print("Verified wheel SHA-256:", self.wheel_digest.hex(), flush=True)

    def wait_idle(self):
        self.phase("waiting", "Waiting for agents and pending requests")
        for _ in range(self.max_polls):
            data = rpc(self.root)
            active = any(value.get("status", {}).get("type") == "active"
                         for bucket in ("threads", "hiddenThreads") for value in data.get(bucket, {}).values())
            if not active and not data.get("requests"):
                return data
            time.sleep(2)
        raise TimeoutError("Bounded idle wait expired")

    def create_backup(self, data):
        self.phase("running", "Creating rollback backup")
        self.previous_pid = data.get("pid")
        self.stop_service()
        self.service_stopped = True
        self.backup = Path(tempfile.mkdtemp(prefix="update-backup-", dir=self.root))
        shutil.copytree(self.runtime, self.backup / "runtime", symlinks=True)
        shutil.copy2(self.root / "state.json", self.backup / "state.json")
        self.state_digest = hashlib.sha256((self.root / "state.json").read_bytes()).digest()
        if hashlib.sha256((self.backup / "state.json").read_bytes()).digest() != self.state_digest:
            raise RuntimeError("State backup does not match the stopped service")
        self.baseline = safe_snapshot(data)
        atomic_json(self.backup / "baseline.json", self.baseline)
        self.backup_ready = True

    def stop_service(self):
        self.command(self.launcher, "--state-dir", self.root, "stop")
        for _ in range(60):
            with (self.root / "service.lock").open("rb") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    pass
            time.sleep(.25)
        raise TimeoutError("Tyrell did not release its service lock")

    def start(self):
        self.command(self.launcher, "--state-dir", self.root, "status")

    def verify_live(self):
        self.phase("running", "Verifying service, providers and persistent state")
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline:
            try:
                data = rpc(self.root)
                current = safe_snapshot(data)
                providers = all(not expected or data.get("providers", {}).get(key, {}).get("connected")
                                for key, expected in self.baseline["providers"].items())
                def preserved(before, after):
                    return (all(after.get(key) == before[key] for key in ("name", "setupCwd", "agentWorktree"))
                            and (not before["plan"] or bool(after.get("plan")))
                            and (not before["historyIds"] or bool(set(before["historyIds"]) & set(after.get("historyIds", []))))
                            and set(before["localHistoryIds"]).issubset(after.get("historyIds", [])))
                mismatched = sum(not preserved(before, current["agents"].get(key, {}))
                                 for key, before in self.baseline["agents"].items())
                checks = {"new_service": bool(data.get("pid") and data["pid"] != self.previous_pid),
                          "agents": mismatched == 0,
                          "tasks": current["taskCount"] >= self.baseline["taskCount"],
                          "providers": providers}
                if all(checks.values()):
                    print("Live checks:", checks, flush=True)
                    return
            except (OSError, RuntimeError, ValueError):
                pass
            time.sleep(1)
        raise TimeoutError("Service/provider/state verification timed out")

    def verify_handoff(self):
        self.phase("running", "Verifying prompt-driven workspace handoff")
        source = r'''
import asyncio, subprocess, tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from tyrell.service import Service
from tyrell.state import status_explanation
from tyrell.worktrees import create_worktree
def git(cwd,*args): return subprocess.check_output(["git","-C",str(cwd),*args],text=True).strip()
async def main():
  with tempfile.TemporaryDirectory(prefix="tyrell-update-verify-") as raw:
    root=Path(raw).resolve(); repo=root/"repo"; repo.mkdir(); git(repo,"init","-b","main")
    git(repo,"config","user.name","Tyrell verify"); git(repo,"config","user.email","verify@example.invalid")
    (repo/"tracked").write_text("base"); git(repo,"add","tracked"); git(repo,"commit","-m","base"); base=git(repo,"rev-parse","HEAD")
    wt=await create_worktree(repo,root/"worktrees","verify","verify",base,detached=True); src=Path(wt["cwd"])
    (src/"tracked").write_text("agent"); (src/"binary.bin").write_bytes(b"\0\xffTYRELL")
    service=Service(root/"state",["unused"]); service.state.connected=True; thread=service.state.thread("verify")
    thread.update(managed=True,codexStorage="private",name="Stable",items=[{"id":"history","type":"userMessage","text":"history"}],plan=[{"step":"kept","status":"inProgress"}],status={"type":"idle"},cwd=wt["cwd"],setupCwd=wt["cwd"],projectRoot=str(repo),agentWorktree=wt)
    service.rpc = SimpleNamespace(call=AsyncMock(return_value={"thread": {"status": {"type": "idle"}}}))
    service.subscribed.add("verify")
    await service.dispatch({"action":"send","threadId":"verify","text":"Flytta till min vanliga checkout och fortsätt där"})
    assert (repo/"tracked").read_text()=="agent" and (repo/"binary.bin").read_bytes()==b"\0\xffTYRELL" and thread["name"]=="Stable" and thread["plan"][0]["step"]=="kept"
    await service.dispatch({"action":"send","threadId":"verify","text":"Flytta arbetet till en isolerad worktree"})
    direct=await service.dispatch({"action":"send","threadId":"verify","text":"Är du där?","clientId":"installed-smoke"})
    duplicate=await service.dispatch({"action":"send","threadId":"verify","text":"Är du där?","clientId":"installed-smoke"})
    assert direct["startedTurn"] is False and direct["delivery"]=="answered" and duplicate["duplicate"] is True
    assert len([item for item in thread["items"] if item.get("clientId")=="installed-smoke"])==1
    thread["agentConfig"] = {"model": "gpt-5.6-sol"}
    request = {"action": "send", "threadId": "verify", "text": "svara", "clientId": "migration-smoke"}
    queued = await service.dispatch(request)
    assert queued["deliveryState"] == "waitingCatalog"
    service.state.models = [{"model": "gpt-6.2-sol", "isDefault": True}]
    service.subscribed.add("verify")
    service.refresh_skills = AsyncMock(return_value=[])
    service.rpc = SimpleNamespace(call=AsyncMock(return_value={"turn": {"id": "test-turn", "status": "inProgress"}}))
    await service.drain_catalog_queue()
    assert service.rpc.call.await_args.args[1]["model"] == "gpt-6.2-sol"
    assert (await service.dispatch(request))["duplicate"]
    service.rpc.call.assert_awaited_once()
    watch = thread["firstProviderWatch"]
    watch["deadline"] = 0
    await service.check_first_provider_event()
    assert service.rpc.call.await_args.args[0] == "turn/interrupt"
    assert any(item.get("clientId") == "migration-smoke" and item["delivery"] == "retryable" for item in thread["items"])
    assert "Task incomplete" in status_explanation({"lastTurnStatus": "completed", "plan": [{"status": "pending"}]})
    assert "Background update waiting" in status_explanation({}, [{"status": "waiting", "phase": "Waiting for agents"}])
asyncio.run(main())
'''
        self.command(self.runtime / "bin/python", "-I", "-c", source)

    def rollback(self):
        self.phase("failed", "Verification failed; restoring previous installation")
        if not self.backup_ready:
            if self.service_stopped:
                self.start()
            return False
        if (self.root / "service.sock").exists():
            try:
                rpc(self.root)
            except OSError:
                pass
            else:
                self.stop_service()
        failed = self.runtime.with_name(self.runtime.name + ".failed-" + self.backup.name)
        self.runtime.rename(failed)
        (self.backup / "runtime").rename(self.runtime)
        shutil.copy2(self.backup / "state.json", self.root / "state.json")
        os.chmod(self.root / "state.json", 0o600)
        if hashlib.sha256((self.root / "state.json").read_bytes()).digest() != self.state_digest:
            raise RuntimeError("Restored state differs from the backup")
        self.start(); self.verify_live()
        shutil.rmtree(failed); shutil.rmtree(self.backup)
        self.phase("rolledBack", "Previous installation and state restored")
        return True

    def verify_provider_turns(self):
        self.phase("running", "Verifying live Codex and Copilot smoke turns")
        for provider in ("codex", "copilot"):
            initial = rpc(self.root)["providers"].get(provider, {})
            if not initial.get("runtimeHealthy") or not initial.get("runtimePid"):
                raise RuntimeError(provider + " runtime is not ready for a live smoke turn")
            tid = rpc(self.root, "create_agent", provider=provider,
                      name="Tyrell smoke " + provider)["threadId"]
            token = "TYRELL_SMOKE_OK"
            deadline = time.monotonic() + 85
            try:
                rpc(self.root, "send", timeout=60, threadId=tid, clientId="incident-smoke-" + tid,
                    text="Reply with exactly " + token + ". Do not use any tools or change files.")
                while time.monotonic() < deadline:
                    snapshot = rpc(self.root, threadId=tid)
                    thread = snapshot["threads"][tid]
                    if thread.get("status", {}).get("type") == "systemError":
                        raise RuntimeError(provider + " reported a smoke turn error")
                    if thread.get("lastTurnStatus") == "completed":
                        if not any(item.get("type") == "agentMessage" and token in item.get("text", "")
                                   for item in thread.get("items", [])):
                            raise RuntimeError(provider + " smoke turn completed without a matching reply")
                        if snapshot["providers"][provider].get("runtimePid") != initial["runtimePid"]:
                            raise RuntimeError(provider + " replaced its runtime during the smoke turn")
                        print(provider + " live smoke verified", flush=True)
                        break
                    time.sleep(1)
                else:
                    raise TimeoutError(provider + " live smoke turn did not finish")
            finally:
                thread = rpc(self.root, threadId=tid)["threads"].get(tid, {})
                if thread.get("status", {}).get("type") == "active":
                    rpc(self.root, "interrupt", threadId=tid)
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        thread = rpc(self.root, threadId=tid)["threads"].get(tid, {})
                        if thread.get("status", {}).get("type") != "active":
                            break
                        time.sleep(1)
                if thread.get("status", {}).get("type") != "active":
                    rpc(self.root, "archive", threadId=tid)

    def run(self):
        try:
            self.validate()
            print("Waiting for all Tyrell agents and pending requests.", flush=True)
            data = self.wait_idle()
            if hashlib.sha256(self.wheel.read_bytes()).digest() != self.wheel_digest:
                raise RuntimeError("The wheel changed while waiting for idle")
            self.create_backup(data)
            self.phase("running", "Installing verified local wheel")
            self.command(self.runtime / "bin/pip", "install", "--force-reinstall", "--no-deps", self.wheel)
            with zipfile.ZipFile(self.wheel) as archive:
                expected = hashlib.sha256(archive.read("tyrell/service.py")).hexdigest()
            code = "import hashlib, pathlib, tyrell.service; print(hashlib.sha256(pathlib.Path(tyrell.service.__file__).read_bytes()).hexdigest())"
            if self.command(self.runtime / "bin/python", "-I", "-c", code).stdout.strip() != expected:
                raise RuntimeError("Installed Tyrell service differs from the wheel")
            self.start()
            self.verify_live()
            self.verify_handoff()
            if self.live_turns:
                self.verify_provider_turns()
            self.phase("verified", "Installation, restart and verification completed")
            print("Installation, restart, providers, state and smoke tests verified.", flush=True)
            shutil.rmtree(self.backup)
            return 0
        except Exception as error:
            print("Update failed:", type(error).__name__, flush=True)
            try:
                if self.rollback():
                    print("Rollback verified.", flush=True)
                    return 2
            except Exception:
                self.phase("failed", "Rollback verification failed; backup retained")
                raise
            raise


def rollback_self_test():
    with tempfile.TemporaryDirectory() as raw:
        root=Path(raw); runtime=root/"runtime"; backup=root/"backup"; runtime.mkdir(); backup.mkdir()
        (runtime/"marker").write_text("old"); state=root/"state"; state.write_text("old")
        (runtime/"launcher").symlink_to("marker")
        shutil.copytree(runtime,backup/"runtime",symlinks=True); shutil.copy2(state,backup/"state")
        assert (backup/"runtime/launcher").is_symlink()
        (runtime/"marker").write_text("broken"); state.write_text("broken")
        runtime.rename(root/"failed"); (backup/"runtime").rename(runtime); shutil.copy2(backup/"state",state)
        assert (runtime/"marker").read_text()=="old" and state.read_text()=="old"
        assert (runtime/"launcher").is_symlink() and (runtime/"launcher").read_text()=="old"


if __name__ == "__main__":
    parser=argparse.ArgumentParser(); parser.add_argument("wheel",nargs="?"); parser.add_argument("--check",action="store_true"); parser.add_argument("--self-test-rollback",action="store_true")
    parser.add_argument("--report-thread")
    parser.add_argument("--remove-wheel", action="store_true")
    parser.add_argument("--live-turns", action="store_true")
    args=parser.parse_args()
    if args.self_test_rollback: rollback_self_test(); print("rollback self-test passed"); raise SystemExit()
    root=Path.home()/".codex-dashboard"; runtime=Path.home()/".local/share/tyrell/recovery-runtime"; launcher=Path.home()/".local/bin/tyrell"
    update=Update(args.wheel,root,runtime,launcher)
    update.report_thread = args.report_thread
    update.live_turns = args.live_turns
    if args.check: update.validate(); print("update prerequisites verified"); raise SystemExit()
    lock_fd = os.open(root / "update.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock_fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = update.run()
        if args.remove_wheel and result in (0, 2):
            update.wheel.unlink()
            try:
                update.wheel.parent.rmdir()
            except OSError:
                pass
    raise SystemExit(result)
