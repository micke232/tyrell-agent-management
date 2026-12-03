"""One workspace transaction shared by chat, UI and CLI."""
import asyncio
from copy import deepcopy
import re
from pathlib import Path
import uuid

from .agent_setup import effective_config
from .checkout_delivery import deliver, rollback, is_delivery_instruction, is_worktree_instruction
from .files_view import workspace_root
from .workspace_changes import changes
from .worktrees import create_worktree, git
from .rpc import RpcError


def intent(text):
    # Match whole commands, never quoted examples, questions or negations.
    value = text.strip().rstrip('.!')
    if '?' in value or '\n' in value:
        return None
    if re.match(r'^(flytta|för över|lägg in|applicera|leverera|deliver|move|transfer|apply)\b', value, re.I):
        if is_delivery_instruction(value):
            return {'mode': 'local'}
        if is_worktree_instruction(value):
            return {'mode': 'worktree'}
        match = re.fullmatch(r'(?:byt till|flytta till|switch to|move to) (?:repo(?:sitory)?|projekt(?:et)?)\s+(.+)', value, re.I)
        if match:
            return {'mode': 'repo', 'path': match[1].strip('"\'')}
    match = re.fullmatch(r'(?:byt till|switch to) (?:repo(?:sitory)?|projekt(?:et)?)\s+(.+)', value, re.I)
    return {'mode': 'repo', 'path': match[1].strip('"\'')} if match else None


class WorkspaceMoves:
    async def bind_workspace(self, thread, destination):
        """Set the provider's sticky cwd now, and roots on every later turn."""
        tid = thread['id']
        provider = thread.get('provider', 'codex')
        if provider == 'copilot':
            await self.copilot_runtime.rebind(thread, destination,
                                            effective_config(self.state.data, 'thread:' + tid))
        elif provider == 'opencode':
            # OpenCode resolves its session directory on the next message.
            # Refuse unsupported live moves instead of pretending they succeeded.
            raise ValueError('Workspace moves currently require Codex or Copilot')
        else:
            if self.rpc is None:
                raise ValueError('Codex must be connected to change its workspace')
            if tid not in self.subscribed:
                await self.subscribe(tid)
            policy = deepcopy(thread.get('reportedAccess', {}).get('sandbox'))
            params = {'threadId': tid, 'cwd': destination}
            if isinstance(policy, dict):
                if policy.get('type') == 'workspaceWrite':
                    policy['writableRoots'] = [destination]
                params['sandboxPolicy'] = policy
            await self.rpc.call('thread/settings/update', params)

    async def move_workspace(self, req):
        tid = req['threadId']
        async with self.locks.setdefault('workspace-move', asyncio.Lock()):
            async with self.locks.setdefault(tid, asyncio.Lock()):
                t = self.state.thread(tid)
                if t.get('workspaceMovePending'):
                    raise ValueError('An interrupted workspace move needs recovery before continuing')
                if t.get('status', {}).get('type') == 'active' or t.get('externalWriter'):
                    raise ValueError('Wait until the agent is idle and has no external writer')
                if any(r.get('params', {}).get('threadId') == tid for r in self.state.requests.values()):
                    raise ValueError('Resolve pending requests before moving the workspace')
                if t.get('provider', 'codex') == 'codex' and self.rpc is not None:
                    try:
                        remote = await self.rpc.call('thread/read', {'threadId': tid, 'includeTurns': False})
                        if remote['thread'].get('status', {}).get('type') == 'active':
                            raise ValueError('The provider still has an active turn; wait before moving')
                    except RpcError as error:
                        if t.get('items') or 'no rollout found' not in str(error):
                            raise
                mode = req['mode']
                if mode not in ('local', 'worktree', 'repo'):
                    raise ValueError('Choose local, worktree or repo')
                old = deepcopy(t)
                source = str(Path(workspace_root(t)).resolve())
                created = result = None
                repo = (t.get('projectRoot') or source) if mode == 'repo' else await git('-C', source, 'rev-parse', '--show-toplevel')
                base = '' if mode == 'repo' else await git('-C', repo, 'rev-parse', 'HEAD')
                worktree = t.get('agentWorktree')
                if mode == 'local':
                    if not worktree:
                        return {'cwd': source, 'threadId': tid, 'unchanged': True}
                    destination = str(Path(worktree['repo']).resolve())
                elif mode == 'repo':
                    destination = str(Path(req['path']).expanduser().resolve(strict=True))
                    if await git('-C', destination, 'rev-parse', '--show-toplevel') != destination:
                        raise ValueError('Select the repository root')
                    # Different projects never receive another repository’s files.
                    # The old workspace and its uncommitted work remain on disk.
                else:
                    if worktree:
                        return {'cwd': source, 'threadId': tid, 'unchanged': True}
                    created = await create_worktree(repo, self.directory / 'worktrees', str(uuid.uuid4()),
                                                    t.get('name') or 'agent', base, detached=True)
                    created['root'] = created['cwd']
                    destination = created['cwd']
                users = self.checkout_users(destination, tid)
                if users:
                    if created:
                        await git('-C', repo, 'worktree', 'remove', '--force', created['cwd'])
                    raise ValueError('The current checkout is already assigned to: ' + ', '.join(users))
                journal = {'source': source, 'destination': destination, 'before': old,
                           'created': created, 'transfer': None, 'phase': 'preparing'}
                t['workspaceMovePending'] = journal
                self.state.save()
                try:
                    if mode != 'repo':
                        transfer = dict(worktree) if mode == 'local' else {
                            'cwd': repo, 'repo': repo, 'destination': destination,
                            'baseCommit': base, 'allowDetached': True}
                        previous = t.get('checkoutDelivery')
                        if previous and destination in (previous.get('source'), previous.get('destination')):
                            transfer['acceptedBaseline'] = previous['backup']
                        delivery_id = uuid.uuid4().hex
                        result = {'backup': str(self.directory / 'delivery-backups' / delivery_id)}
                        journal['transfer'] = result
                        self.state.save()
                        operation = asyncio.create_task(asyncio.to_thread(
                            deliver, transfer, self.directory / 'delivery-backups', delivery_id))
                        try:
                            result = await asyncio.shield(operation)
                        except asyncio.CancelledError:
                            # A cancelled await does not stop filesystem work in a
                            # worker thread. Wait before attempting rollback.
                            result = await operation
                            raise
                        journal.update(transfer=result, phase='binding')
                        self.state.save()
                    await self.bind_workspace(t, destination)
                    records = await changes(destination, 'HEAD')
                    t.update(cwd=destination, setupCwd=destination, runtimeWorkspaceRoots=[destination],
                             filesSource='git', filesBase='HEAD', changedFiles=dict(records), filesError='',
                             activity='Workspace ready', workspaceRevision=t.get('workspaceRevision', 0) + 1)
                    for field in ('plan', 'planTurnId', 'planExplanation', 'planSource', 'name', 'items'):
                        if field in old:
                            t[field] = deepcopy(old[field])
                    t.setdefault('agentConfig', {})['useWorktree'] = mode == 'worktree'
                    if mode == 'worktree':
                        t['agentWorktree'] = created
                    else:
                        if worktree:
                            t['deliveredFromWorktree'] = t.pop('agentWorktree')
                        t['projectRoot'] = destination
                    if result:
                        t['checkoutDelivery'] = result
                    t.setdefault('projectWorkspaces', {})[repo] = {'cwd': source, 'worktree': worktree}
                    text = req.get('text') or 'Change workspace to ' + destination
                    items = t.setdefault('items', [])
                    if not req.get('clientId') or not any(item.get('clientId') == req['clientId'] for item in items):
                        items.append({'id': str(uuid.uuid4()), 'type': 'userMessage', 'text': text,
                                      'clientId': req.get('clientId'), 'delivery': 'accepted', 'local': True})
                    items.extend([
                        {'id': str(uuid.uuid4()), 'type': 'appNotice', 'local': True,
                         'text': 'Workspace ready: ' + destination + '. History and plan preserved.'}])
                    t.pop('workspaceMovePending', None)
                    self.state.save()
                    return {'threadId': tid, 'cwd': destination, 'workspaceMove': result or {'mode': mode}, 'mode': mode,
                            'files': {'root': destination, 'records': dict(records), 'base': 'HEAD', 'error': ''}}
                except BaseException:
                    # If rollback is uncertain, retain the journal and block new turns.
                    try:
                        if result:
                            await asyncio.to_thread(rollback, result)
                        await self.bind_workspace(old, source)
                        if created:
                            await git('-C', repo, 'worktree', 'remove', '--force', created['cwd'])
                        t.clear()
                        t.update(old)
                    except Exception as recovery_error:
                        t['activity'] = 'Workspace recovery required: ' + type(recovery_error).__name__
                        t['status'] = {'type': 'systemError'}
                    self.state.save()
                    raise

    async def recover_workspaces(self):
        for t in list(self.state.data['threads'].values()):
            journal = t.get('workspaceMovePending')
            if not journal:
                continue
            try:
                if journal.get('transfer'):
                    await asyncio.to_thread(rollback, journal['transfer'])
                await self.bind_workspace(journal['before'], journal['source'])
                if journal.get('created'):
                    created = journal['created']
                    await git('-C', created['repo'], 'worktree', 'remove', '--force', created['cwd'])
                before = journal['before']
                t.clear()
                t.update(before)
                t['activity'] = 'Interrupted workspace move rolled back'
                self.state.save()
            except Exception:
                t['activity'] = 'Workspace recovery pending; provider must reconnect'
