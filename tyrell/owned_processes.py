"""Track only process groups created by Tyrell, never kill by process name.

Recorded birth signatures protect against PID reuse. Children (including MCP
servers) are recorded while their owning provider group is alive.
"""
import asyncio
import contextlib
import hashlib
import json
import os
from pathlib import Path
import signal


async def table():
    proc = await asyncio.create_subprocess_exec('ps', '-axo', 'pid=,pgid=,lstart=,command=',
                                               stdout=asyncio.subprocess.PIPE)
    output, _ = await asyncio.wait_for(proc.communicate(), 5)
    rows = {}
    for line in output.decode(errors='replace').splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
            rows[int(fields[0])] = {'group': int(fields[1]),
                'birth': hashlib.sha256(fields[2].encode()).hexdigest()}
    return rows


class OwnedProcesses:
    def __init__(self, directory):
        self.path = Path(directory) / 'owned-processes.json'
        self.groups = {}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.groups))
        temporary.chmod(0o600)
        temporary.replace(self.path)

    async def register(self, process):
        rows = await table()
        root = rows.get(process.pid)
        if not root or root['group'] != process.pid:
            raise RuntimeError('Provider did not start in its own process group')
        self.groups[str(process.pid)] = {str(pid): row for pid, row in rows.items()
                                        if row['group'] == process.pid}
        self.save()

    async def refresh(self):
        rows = await table()
        changed = False
        for group, members in self.groups.items():
            # Never adopt a new process into a group whose recorded leader died.
            if rows.get(int(group)) == members.get(group):
                for pid, row in rows.items():
                    if row['group'] == int(group) and members.get(str(pid)) != row:
                        members[str(pid)] = row
                        changed = True
        if changed:
            self.save()

    async def cleanup(self, group=None):
        rows = await table()
        groups = list(self.groups) if group is None else [str(group)]
        targets = {}
        for key in groups:
            members = self.groups.get(key, {})
            if rows.get(int(key)) == members.get(key) and key in members:
                members.update({str(pid): row for pid, row in rows.items() if row['group'] == int(key)})
            targets.update({int(pid): row for pid, row in members.items() if rows.get(int(pid)) == row})
        for pid in targets:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
        if targets:
            await asyncio.sleep(.2)
            current = await table()
            for pid, identity in targets.items():
                if current.get(pid) == identity:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)
        for key in groups:
            self.groups.pop(key, None)
        self.save()

    async def recover(self):
        if self.path.exists():
            self.groups = json.loads(self.path.read_text())
            await self.cleanup()


async def stop_group(process):
    """An owned child is a session leader; its group can contain MCP children."""
    if process is None:
        return
    # Only use killpg when the child is still alive and its PGID is its PID.
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            if os.getpgid(process.pid) == process.pid:
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                if os.getpgid(process.pid) == process.pid:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            await process.wait()
