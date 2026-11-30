"""Opt-in live Codex acceptance: temporary repos/state, same real thread, no project edits."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

# --installed intentionally imports the installed package, not this checkout.
if '--installed' not in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tyrell.service import Service
from tyrell.rpc import Rpc


def git(cwd, *args):
    return subprocess.check_output(['git', '-C', str(cwd), *args], text=True).strip()


async def main():
    with tempfile.TemporaryDirectory(prefix='tyrell-live-', dir='/tmp') as raw:
        root = Path(raw).resolve(); repo = root/'repo'; repo.mkdir()
        git(repo, 'init', '-b', 'main'); git(repo,'config','user.name','Tyrell test')
        git(repo,'config','user.email','test@example.invalid')
        (repo/'tracked').write_text('base');git(repo,'add','.');git(repo,'commit','-m','fixture')
        service = Service(root/'state', [shutil.which('codex'), 'app-server', 'proxy'])
        rpc = Rpc(service.command, service.codex_event, service.on_request, env=service.codex_env,
                  owner=service.owned_processes)
        service.rpc = rpc
        try:
            await rpc.connect()
            service.state.connected = True
            service.state.models = (await rpc.call('model/list', {}))['data']
            result = await rpc.call('thread/start', {'cwd':str(repo),'sandbox':'read-only','approvalPolicy':'never'})
            thread = service.state.merge_thread(result['thread'])
            tid = thread['id']; thread.update(managed=True, codexStorage='private', name='Acceptance test',
                projectRoot=str(repo), setupCwd=str(repo), reportedAccess={'sandbox':result['sandbox']},
                agentConfig={'useWorktree':False,'fileAccess':'Read only','approvalMode':'Never'})
            service.subscribed.add(tid)
            async def turn(text):
                before = thread.get('lastCompletedTurnId')
                await service.send_message(tid, text)
                async def wait():
                    while not thread.get('lastCompletedTurnId') or thread.get('lastCompletedTurnId') == before:
                        await asyncio.sleep(.2)
                await asyncio.wait_for(wait(),90)
                assert thread['lastTurnStatus']=='completed', thread.get('activity')
                return '\n'.join(i.get('text','') for i in thread['items'] if i.get('type')=='agentMessage')
            await turn('Remember marker TYRELL_ACCEPTANCE_29. Reply only OK. Do not call tools.')
            original = await rpc.call('thread/read', {'threadId':tid, 'includeTurns':True})
            thread['plan']=[{'step':'Preserve this plan','status':'pending'}]
            (repo/'tracked').write_text('staged');git(repo,'add','tracked')
            (repo/'tracked').write_text('unstaged');(repo/'binary').write_bytes(b'\0\xff')
            move = await service.dispatch({'action':'send','threadId':tid,'text':'Flytta arbetet till en isolerad worktree'})
            wt=Path(move['cwd'])
            assert thread['plan'][0]['step']=='Preserve this plan'
            assert git(wt,'show',':tracked')=='staged' and (wt/'tracked').read_text()=='unstaged'
            assert (wt/'binary').read_bytes()==b'\0\xff'
            response=await turn('Reply with the remembered marker and your current working directory from environment context. Do not use tools or continue old work.')
            assert 'TYRELL_ACCEPTANCE_29' in response and str(wt) in response, response
            remote=await rpc.call('thread/read',{'threadId':tid,'includeTurns':True})
            assert Path(remote['thread']['cwd']).resolve()==wt.resolve()
            assert remote['thread']['turns'][0]['id']==original['thread']['turns'][0]['id']
            await service.dispatch({'action':'send','threadId':tid,'text':'Flytta till min vanliga checkout och fortsätt där'})
            assert thread['id']==tid and thread['name']=='Acceptance test'
            assert thread['runtimeWorkspaceRoots']==[str(repo)]
            response=await turn('Reply with the remembered marker and your current working directory from environment context. Do not use tools or continue old work.')
            assert str(repo) in response and 'TYRELL_ACCEPTANCE_29' in response
            remote=await rpc.call('thread/read',{'threadId':tid,'includeTurns':True})
            assert Path(remote['thread']['cwd']).resolve()==repo
            assert len(remote['thread']['turns'])==3
            assert git(repo,'show',':tracked')=='staged' and (repo/'binary').read_bytes()==b'\0\xff'
            print(json.dumps({'result':'PASS','sameThread':True,'realModelTurns':3,
                'historyPreserved':True,'workspaceCwdVerified':True,'stagedBinaryRoundtrip':True}),flush=True)
        finally:
            await service.copilot_runtime.close()
            await rpc.close()
            await service.owned_processes.cleanup()


asyncio.run(main())
