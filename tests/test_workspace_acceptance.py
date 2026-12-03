import asyncio
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

from test_workspace_handoff import git
from tyrell.checkout_delivery import deliver
from tyrell.workspace_move import intent
from tyrell.service import Service
from tyrell.rpc import Rpc
from tyrell.state import State
from tyrell.worktrees import create_worktree


class AcceptanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / 'repo'; self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'file').write_text('base')
        git(self.repo, 'add', '.'); git(self.repo, 'commit', '-m', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD')
        self.service = Service(self.root / 'state', [sys.executable, '-B', str(Path(__file__).parent / 'fake_codex.py')])
        self.service.rpc = Rpc(self.service.command, self.service.state.event, self.service.on_request)
        await self.service.rpc.connect()
        self.addAsyncCleanup(self.service.rpc.close)
        self.service.state.connected = True
        result = await self.service.rpc.call('thread/start', {'cwd': str(self.repo)})
        self.tid = result['thread']['id']
        self.t = self.service.state.merge_thread(result['thread'])
        self.t.update(managed=True, name='Keep name', projectRoot=str(self.repo), setupCwd=str(self.repo),
                      plan=[{'step': 'Keep plan', 'status': 'pending'}])
        self.service.subscribed.add(self.tid)

    async def move(self, mode, **kw):
        return await self.service.dispatch(dict(action='workspace_move', threadId=self.tid, mode=mode, **kw))

    async def test_staged_unstaged_binary_roundtrip_and_real_rpc_cwd(self):
        (self.repo / 'file').write_text('staged')
        git(self.repo, 'add', 'file')
        (self.repo / 'file').write_text('unstaged')
        (self.repo / 'binary').write_bytes(b'\0\xff')
        moved = await self.move('worktree')
        worktree = Path(moved['cwd'])
        self.assertEqual(git(worktree, 'show', ':file'), 'staged')
        self.assertEqual((worktree / 'file').read_text(), 'unstaged')
        self.assertEqual((worktree / 'binary').read_bytes(), b'\0\xff')
        remote = await self.service.rpc.call('thread/read', {'threadId': self.tid})
        self.assertEqual(remote['thread']['cwd'], str(worktree))
        (worktree / 'file').write_text('more work')
        await self.move('local')
        self.assertEqual((self.repo / 'file').read_text(), 'more work')
        self.assertEqual(git(self.repo, 'show', ':file'), 'staged')
        self.assertEqual(self.t['name'], 'Keep name')
        self.assertEqual(self.t['plan'][0]['step'], 'Keep plan')
        self.assertFalse(self.t['agentConfig']['useWorktree'])
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD'), self.base)
        self.assertEqual(git(self.repo, 'branch', '--show-current'), 'main')

    async def test_empty_prework_move_and_repo_switch_preserve_old_files(self):
        await self.move('worktree')
        self.assertTrue(self.t['agentWorktree'])
        other = self.root / 'other'; other.mkdir()
        git(other, 'init', '-b', 'main'); git(other, 'config', 'user.name', 'Test')
        git(other, 'config', 'user.email', 'test@example.invalid')
        git(other, 'commit', '--allow-empty', '-m', 'other')
        source = Path(self.t['cwd']); (source / 'unsaved').write_text('keep')
        unauthorized = 'Flytta inte till repo ' + str(other)
        self.assertIsNone(intent(unauthorized))
        awaiting_catalog = await self.service.dispatch({'action': 'send', 'threadId': self.tid, 'text': unauthorized})
        self.assertEqual(awaiting_catalog['deliveryState'], 'waitingCatalog')
        self.assertEqual(self.t['cwd'], str(source))
        self.assertEqual((self.repo / 'file').read_text(), 'base')
        self.assertFalse((other / 'unsaved').exists())
        self.t['items'].append({'id': 'previous', 'type': 'agentMessage', 'text': 'Previous context'})
        moved = await self.service.dispatch({'action': 'send', 'threadId': self.tid, 'text': 'Byt arbetsyta till ' + str(other)})
        self.assertEqual(moved['threadId'], self.tid)
        self.assertEqual(moved['files']['root'], str(other))
        self.assertEqual(self.t['cwd'], str(other))
        self.assertEqual(self.t['runtimeWorkspaceRoots'], [str(other)])
        self.assertEqual(self.t['plan'][0]['step'], 'Keep plan')
        self.assertTrue(any(item['id'] == 'previous' for item in self.t['items']))
        self.assertTrue(any(item['id'].startswith('workspace-move-') for item in self.t['items']))
        self.assertEqual((source / 'unsaved').read_text(), 'keep')
        self.assertFalse((other / 'unsaved').exists())
        self.assertNotIn('agentWorktree', self.t)
        self.service.refresh_skills = AsyncMock(return_value=[])
        real_rpc = self.service.rpc.call
        self.service.rpc.call = AsyncMock(wraps=real_rpc)
        await self.service.send_message(self.tid, 'Reply OK only')
        method, params = self.service.rpc.call.await_args.args
        self.assertEqual(method, 'turn/start')
        self.assertEqual(params['cwd'], str(other))
        self.assertEqual(params['runtimeWorkspaceRoots'], [str(other)])
        self.assertIn(str(other), params['additionalContext']['dashboard-workspace']['value'])
        self.assertNotIn('dashboard-worktree', params['additionalContext'])

    async def test_provider_failure_rolls_back_files_index_and_metadata(self):
        (self.repo / 'file').write_text('changed')
        before = deepcopy(self.t)
        real = self.service.bind_workspace
        calls = []
        async def fail_once(t, dest):
            calls.append(dest)
            if len(calls) == 1:
                raise RuntimeError('injected provider failure')
            return await real(t, dest)
        self.service.bind_workspace = fail_once
        with self.assertRaisesRegex(RuntimeError, 'injected'):
            await self.move('worktree')
        self.assertEqual(self.t, before)
        self.assertEqual((self.repo / 'file').read_text(), 'changed')
        self.assertEqual(len(git(self.repo, 'worktree', 'list', '--porcelain').split('worktree ')), 2)

    async def test_interrupted_journal_recovery_and_send_block(self):
        (self.repo / 'file').write_text('changed')
        self.service.bind_workspace = AsyncMock(side_effect=RuntimeError('offline'))
        with self.assertRaises(RuntimeError): await self.move('worktree')
        self.assertIn('workspaceMovePending', self.t)
        with self.assertRaisesRegex(ValueError, 'recovery'):
            await self.service.send_message(self.tid, 'continue')
        self.service.bind_workspace = AsyncMock()
        await self.service.recover_workspaces()
        self.assertNotIn('workspaceMovePending', self.t)
        self.assertEqual(self.t['cwd'], str(self.repo))

    async def test_dirty_unrelated_destination_is_blocked(self):
        wt = await create_worktree(self.repo, self.root / 'wt', 'x', 'x', self.base, detached=True)
        (Path(wt['cwd']) / 'file').write_text('agent')
        (self.repo / 'unrelated').write_text('user')
        with self.assertRaisesRegex(ValueError, 'local changes'): deliver(wt, self.root / 'backups')
        self.assertEqual((self.repo / 'file').read_text(), 'base')

    async def test_concurrent_writers_are_serialized(self):
        a = await create_worktree(self.repo, self.root / 'wt', 'a', 'a', self.base, detached=True)
        b = await create_worktree(self.repo, self.root / 'wt', 'b', 'b', self.base, detached=True)
        self.t.update(cwd=a['cwd'], setupCwd=a['cwd'], agentWorktree=a)
        response = await self.service.rpc.call('thread/start', {'cwd': b['cwd']})
        other_id = response['thread']['id']
        t = self.service.state.merge_thread(response['thread'])
        t.update(managed=True, cwd=b['cwd'], setupCwd=b['cwd'], agentWorktree=b, status={'type':'idle'})
        self.service.bind_workspace = AsyncMock()
        results = await asyncio.gather(self.move('local'), self.service.move_workspace({'threadId':other_id,'mode':'local'}), return_exceptions=True)
        self.assertEqual(sum(isinstance(r, ValueError) for r in results), 1)

    async def test_greetings_status_and_negated_move_never_start_work(self):
        self.t['plan'] = [{'step':'Old task', 'status':'pending'}]
        for text in ('hej', 'hur går det?', 'är du klar?', 'status'):
            result = await self.service.dispatch({'action':'send','threadId':self.tid,'text':text})
            self.assertFalse(result['startedTurn'])
        remote = await self.service.rpc.call('thread/read', {'threadId':self.tid})
        self.assertFalse(remote['thread']['turns'])
        for text in ('Kan du förklara ”Flytta till min vanliga checkout”?', 'Flytta inte till min vanliga checkout', 'Exempel: Flytta till min vanliga checkout'):
            self.assertIsNone(intent(text))
        self.service.state.save()
        self.assertEqual(State(self.root / 'state').thread(self.tid)['plan'][0]['step'], 'Old task')

    async def test_symlink_parent_cannot_write_outside_destination(self):
        wt = await create_worktree(self.repo, self.root / 'wt', 'x', 'x', self.base, detached=True)
        source = Path(wt['cwd']); (source/'dir').mkdir(); (source/'dir'/'file').write_text('agent')
        outside = self.root/'outside'; outside.mkdir(); (self.repo/'dir').symlink_to(outside)
        with self.assertRaises(ValueError): deliver(wt, self.root/'backups')
        self.assertFalse((outside/'file').exists())

    async def test_start_defaults_to_local_and_explicit_worktree_is_tracked(self):
        from tyrell.agent_setup import effective_config
        self.assertFalse(effective_config(self.service.state.data)['useWorktree'])
        self.service.state.data['threads'].pop(self.tid)
        for choice in ('local', 'worktree'):
            planned = await self.service.dispatch({'action':'plan','repo':str(self.repo),'title':choice,'prompt':'Reply OK only'})
            task = await self.service.dispatch({'action':'start','taskId':planned['id'],'workspace':choice})
            thread = self.service.state.thread(task['threadId'])
            if choice == 'local':
                self.assertEqual(thread['setupCwd'], str(self.repo))
                self.assertNotIn('agentWorktree', thread)
            else:
                self.assertNotEqual(thread['setupCwd'], str(self.repo))
                self.assertEqual(thread['agentWorktree']['cwd'], task['cwd'])
            await asyncio.sleep(.85)

    async def test_cli_workspace_uses_same_transaction(self):
        import json
        import subprocess
        import tyrell
        self.service.state.save()
        socket = str(self.service.directory / 'service.sock')
        server = await asyncio.start_unix_server(self.service.client, socket, limit=32*1024*1024)
        try:
            result = await asyncio.to_thread(subprocess.run, [sys.executable, '-B', '-m', 'tyrell',
                '--state-dir', str(self.service.directory), 'workspace', self.tid, 'worktree'],
                cwd=str(Path(tyrell.__file__).parent.parent), capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['cwd'], self.t['cwd'])
            self.assertIn('agentWorktree', self.t)
        finally:
            server.close(); await server.wait_closed()
