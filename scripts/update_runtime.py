"""One-shot local update. Run outside Tyrell, with explicit executable paths.

Keeps backups, waits for shutdown, and reports rollback failures as failures.
No launchd job or retry loop is installed. Requires Python 3.9+.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import zipfile


def snapshot(state):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(str(state / 'service.sock'))
        sock.sendall(b'{"action":"snapshot"}\n')
        response = json.loads(sock.makefile('rb').readline(32 * 1024 * 1024))
    if 'error' in response:
        raise RuntimeError(response['error'])
    return response['result']


def idle(data):
    return not data.get('requests') and not any(
        t.get('status', {}).get('type') == 'active'
        for bucket in ('threads', 'hiddenThreads')
        for t in data.get(bucket, {}).values())


def stop(state):
    try:
        data = snapshot(state)
    except (FileNotFoundError, ConnectionRefusedError):
        return
    if not idle(data):
        raise RuntimeError('An agent or request is active; refusing to stop')
    os.kill(data['pid'], signal.SIGTERM)
    for _ in range(150):
        if not (state / 'service.pid').exists():
            # PID file is removed only after the socket and final state save.
            return
        time.sleep(.1)
    raise RuntimeError('Service did not finish shutting down')


def verify(state, required, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            data = snapshot(state)
            if (not data.get('error') and not data.get('backgroundErrors')
                    and all(data.get('providers', {}).get(p, {}).get('connected')
                            for p in required)):
                return data
        except (OSError, ValueError, RuntimeError):
            pass
        time.sleep(.5)
    raise RuntimeError('Provider health verification timed out')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('runtime', 'state', 'wheel', 'codex', 'node'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--require-provider', action='append', default=['codex'])
    args = parser.parse_args()
    runtime, state = args.runtime.absolute(), args.state.absolute()
    python = runtime / 'bin/python'
    for executable in (python, args.codex, args.node):
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise RuntimeError('Executable unavailable: ' + str(executable))
    env = dict(os.environ)
    env['PATH'] = ':'.join(dict.fromkeys([
        str(args.codex.absolute().parent), str(args.node.absolute().parent),
        '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin', '/usr/sbin', '/sbin',
        *env.get('PATH', '').split(':')]))
    # Preflight before touching the running service.
    for command in ([str(python), '-m', 'pip', '--version'],
                    [str(args.codex), '--version'], [str(args.node), '--version']):
        subprocess.run(command, env=env, check=True, timeout=20, cwd='/tmp')
    with zipfile.ZipFile(args.wheel) as wheel:
        if wheel.testzip():
            raise RuntimeError('Wheel is corrupt')
        expected = {n: wheel.read(n) for n in wheel.namelist()
                    if n.startswith('tyrell/') and n.endswith('.py')}
    lock = (state / 'update.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    deadline = time.monotonic() + 300
    while True:
        try:
            ready = idle(snapshot(state))
        except (FileNotFoundError, ConnectionRefusedError):
            ready = True
        if ready:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError('Timed out waiting for idle agents')
        time.sleep(1)
    backup = Path(tempfile.mkdtemp(prefix='update-backup-', dir=str(state)))
    shutil.copytree(runtime, backup / 'runtime', symlinks=True)
    stop(state)
    shutil.copy2(state / 'state.json', backup / 'state.json')
    baseline = json.loads((backup / 'state.json').read_text())
    print('Backup:', backup, flush=True)

    def start():
        with (state / 'service.log').open('a') as log:
            subprocess.Popen([str(python), '-B', '-m', 'tyrell', '--state-dir',
                              str(state), '--codex', str(args.codex.absolute()), 'service'],
                             cwd='/tmp', env=env, stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, start_new_session=True)
        return verify(state, args.require_provider)

    try:
        subprocess.run([str(python), '-m', 'pip', 'install', '--no-index', '--no-deps',
                        '--force-reinstall', str(args.wheel.absolute())],
                       env=env, cwd='/tmp', check=True, timeout=120)
        package = subprocess.check_output([str(python), '-c',
            'import pathlib,tyrell; print(pathlib.Path(tyrell.__file__).parent.parent)'],
            env=env, cwd='/tmp', text=True).strip()
        if not all((Path(package) / n).read_bytes() == content for n, content in expected.items()):
            raise RuntimeError('Installed files differ from wheel')
        live = start()
        for _ in range(4):
            time.sleep(5)
            current = verify(state, args.require_provider, timeout=5)
            if current['pid'] != live['pid']:
                raise RuntimeError('Service unexpectedly restarted')
        saved = json.loads((state / 'state.json').read_text())
        for bucket in ('threads', 'archived'):
            for tid, thread in baseline.get(bucket, {}).items():
                restored = saved.get('threads', {}).get(tid) or saved.get('archived', {}).get(tid)
                if restored is None:
                    raise RuntimeError('An agent record is missing')
                for field in ('name', 'cwd', 'setupCwd', 'agentWorktree'):
                    if restored.get(field) != thread.get(field):
                        raise RuntimeError('Agent metadata changed: ' + field)
        print('UPDATE VERIFIED:', live['pid'], flush=True)
    except Exception:
        print('Update failed; attempting rollback. Backup retained:', backup, flush=True)
        stop(state)
        runtime.rename(backup / 'failed-runtime')
        shutil.copytree(backup / 'runtime', runtime, symlinks=True)
        shutil.copy2(backup / 'state.json', state / 'state.json')
        start()  # Failure propagates; never print success on timeout.
        print('ROLLBACK VERIFIED', flush=True)
        raise


if __name__ == '__main__':
    main()
