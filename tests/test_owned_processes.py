import asyncio
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from tyrell.owned_processes import OwnedProcesses


class OwnedProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_reused_pid_is_never_killed(self):
        with tempfile.TemporaryDirectory() as raw:
            registry = OwnedProcesses(raw)
            registry.groups = {'123': {'123': {'group': 123, 'birth': 'original'}}}
            with patch('tyrell.owned_processes.table', AsyncMock(return_value={123:{'group':123,'birth':'different'}})), patch('tyrell.owned_processes.os.kill') as kill:
                await registry.cleanup()
                kill.assert_not_called()

    async def test_recovery_removes_owned_provider_children_not_unrelated_process(self):
        with tempfile.TemporaryDirectory() as raw:
            marker = Path(raw)/'child'
            code = "import subprocess,sys,time; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(60)"
            owner = await asyncio.create_subprocess_exec(sys.executable, '-c', code, str(marker), start_new_session=True)
            unrelated = await asyncio.create_subprocess_exec(sys.executable, '-c', 'import time; time.sleep(60)', start_new_session=True)
            try:
                for _ in range(100):
                    if marker.exists(): break
                    await asyncio.sleep(.02)
                registry = OwnedProcesses(raw); await registry.register(owner); await registry.refresh()
                child = int(marker.read_text())
                identities = json.loads(registry.path.read_text())
                self.assertIn(str(child), identities[str(owner.pid)])
                await OwnedProcesses(raw).recover()
                await asyncio.wait_for(owner.wait(), 3)
                self.assertIsNone(unrelated.returncode)
                self.assertEqual(json.loads(registry.path.read_text()), {})
            finally:
                for proc in (owner, unrelated):
                    if proc.returncode is None:
                        os.killpg(proc.pid, signal.SIGKILL)
                    await proc.wait()
