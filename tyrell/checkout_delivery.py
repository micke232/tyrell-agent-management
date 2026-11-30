"""Transactional delivery of an agent worktree into its registered checkout."""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
import tempfile
import uuid
from pathlib import Path


DELIVERY_PATTERNS = (
    r"\bdeliver changes to checkout\b",
    r"\bflytta till min vanliga checkout(?: och fortsätt där)?\b",
    r"\b(?:lägg in|applicera|leverera|för över|flytta) (?:de här |agentens |mina )?ändringar(?:na)? (?:lokalt )?(?:till|i|på) (?:min|den|min vanliga|den vanliga) (?:branch|branchen|checkout)\b",
    r"\b(?:apply|deliver|transfer|move) (?:the |these |my |agent )?changes (?:locally )?(?:to|into|in) (?:my|the|my normal|the normal) (?:branch|checkout)\b",
)
WORKTREE_PATTERNS = (
    r"\b(?:flytta|för över) (?:arbetet|ändringarna|sessionen) till en isolerad worktree\b",
    r"\b(?:move|transfer) (?:the )?(?:work|changes|session) to an isolated worktree\b",
)


def is_delivery_instruction(text):
    normalized = " ".join(str(text).casefold().split())
    return any(re.search(pattern, normalized) for pattern in DELIVERY_PATTERNS)


def is_worktree_instruction(text):
    normalized = " ".join(str(text).casefold().split())
    return any(re.search(pattern, normalized) for pattern in WORKTREE_PATTERNS)


def _git(cwd, *args, text=True):
    result = subprocess.run(
        ("git", "-C", str(cwd), *args), stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=False,
        env=dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0"),
    )
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "Git command failed")
    return result.stdout.decode(errors="surrogateescape").strip() if text else result.stdout


def _root(path):
    return Path(_git(path, "rev-parse", "--show-toplevel")).resolve()


def _common(path):
    value = Path(_git(path, "rev-parse", "--git-common-dir"))
    return (Path(path) / value).resolve()


def _changed_paths(source, base):
    raw = _git(source, "diff", "--name-only", "-z", "--no-renames", base, "--", text=False)
    untracked = _git(source, "ls-files", "--others", "--exclude-standard", "-z", text=False)
    names = {os.fsdecode(value) for value in (raw + untracked).split(b"\0") if value}
    for name in names:
        candidate = Path(name)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError("Git reported an unsafe path")
    return sorted(names)


def _entry(path):
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return {"kind": "missing"}
    if stat.S_ISLNK(mode):
        return {"kind": "symlink", "target": os.readlink(path)}
    if stat.S_ISREG(mode):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return {"kind": "file", "sha256": digest.hexdigest(), "executable": bool(mode & stat.S_IXUSR)}
    if stat.S_ISDIR(mode):
        return {"kind": "directory"}
    return {"kind": "special"}


def _base_entry(repo, base, name):
    try:
        mode, _, blob = _git(repo, "ls-tree", base, "--", name).split(None, 2)
    except ValueError:
        return {"kind": "missing"}
    if not blob:
        return {"kind": "missing"}
    object_id = blob.split("\t", 1)[0]
    if mode == "120000":
        return {"kind": "symlink", "target": os.fsdecode(_git(repo, "cat-file", "blob", object_id, text=False))}
    if mode in ("100644", "100755"):
        content = _git(repo, "cat-file", "blob", object_id, text=False)
        return {"kind": "file", "sha256": hashlib.sha256(content).hexdigest(), "executable": mode == "100755"}
    return {"kind": "special"}


def _remove(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _ordered(paths, entries):
    """Remove deep paths before creating their shallower replacements."""
    missing = sorted((name for name in paths if entries[name]["kind"] == "missing"),
                     key=lambda name: len(Path(name).parts), reverse=True)
    present = sorted((name for name in paths if entries[name]["kind"] != "missing"),
                     key=lambda name: len(Path(name).parts))
    return missing + present


def _copy_entry(source, destination, expected):
    if expected["kind"] == "missing":
        _remove(destination)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    if expected["kind"] == "symlink":
        temporary = destination.parent / ('.tyrell-' + uuid.uuid4().hex)
        try:
            temporary.symlink_to(os.readlink(source))
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    elif expected["kind"] == "file":
        _atomic_copy(source, destination)
    elif expected["kind"] == "directory":
        destination.mkdir(parents=True, exist_ok=True)
    else:
        raise ValueError("Special files cannot be delivered: " + str(source))


def _atomic_copy(source, destination):
    fd, name = tempfile.mkstemp(prefix='.tyrell-', dir=destination.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        shutil.copy2(source, temporary, follow_symlinks=False)
        with temporary.open('rb') as stream:
            os.fsync(stream.fileno())
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def _write_manifest(backup, manifest):
    temporary = backup / 'manifest.tmp'
    with temporary.open('w') as stream:
        json.dump(manifest, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(backup / 'manifest.json')


def _backup_entry(path, backup_path, entry):
    if entry["kind"] == "missing":
        return
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    if entry["kind"] == "symlink":
        backup_path.symlink_to(os.readlink(path))
    elif entry["kind"] == "file":
        shutil.copy2(path, backup_path, follow_symlinks=False)
    else:
        raise ValueError("A changed destination path is not a regular file or symbolic link: " + str(path))


def _restore_entry(backup_path, destination, entry):
    _remove(destination)
    if entry["kind"] == "missing":
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    if entry["kind"] == "symlink":
        destination.symlink_to(os.readlink(backup_path))
    elif entry["kind"] == "file":
        shutil.copy2(backup_path, destination, follow_symlinks=False)
    else:
        raise ValueError("Cannot restore a non-file backup: " + str(destination))


def deliver(worktree, backup_root, delivery_id=None):
    """Apply source changes to its registered checkout or leave it untouched."""
    source = _root(worktree["cwd"])
    destination = Path(worktree.get("destination") or worktree["repo"]).resolve()
    base = worktree.get("baseCommit")
    if not base:
        raise ValueError("The agent worktree has no recorded base commit")
    if _root(destination) != destination:
        raise ValueError("The registered checkout is no longer the repository root")
    if source == destination or _common(source) != _common(destination):
        raise ValueError("The agent worktree and registered checkout are not from the same repository")
    try:
        branch = _git(destination, "symbolic-ref", "--quiet", "--short", "HEAD")
    except ValueError:
        if not worktree.get("allowDetached"):
            raise ValueError("The registered checkout must be on a branch")
        branch = None
    _git(source, "cat-file", "-e", base + "^{commit}")
    _git(destination, "merge-base", "--is-ancestor", base, "HEAD")
    destination_head = _git(destination, "rev-parse", "HEAD")
    if _git(source, 'rev-parse', 'HEAD') != destination_head:
        raise ValueError('Workspace HEAD revisions differ; reconcile branches before transferring changes')
    base = destination_head
    paths = _changed_paths(source, base)
    accepted = None
    if worktree.get('acceptedBaseline'):
        previous = json.loads((Path(worktree['acceptedBaseline']) / 'manifest.json').read_text())
        if str(destination) not in (previous['source'], previous['destination']):
            raise ValueError('Previous delivery does not belong to this checkout')
        accepted = {e['path']: e['desired'] for e in previous['paths']}
        actual = set(_changed_paths(destination, base))
        stage_hash = hashlib.sha256(_git(destination, 'diff', '--cached', '--binary', '--full-index', base, '--', text=False)).hexdigest()
        if (actual - set(accepted) or stage_hash != previous.get('stagedHash')
                or any(_entry(destination / n) != e for n, e in accepted.items())):
            raise ValueError('The previous workspace has new local changes; refusing to overwrite them')
        paths = sorted(set(paths) | set(accepted))
    # Never follow an intermediate symlink out of either workspace.
    for name in paths:
        for root in (source, destination):
            if any(p.is_symlink() for p in (root / name).parents if p != root and root in p.parents):
                raise ValueError("A changed path has a symbolic-link parent: " + name)
    desired = {name: _entry(source / name) for name in paths}
    unsupported = [name for name, entry in desired.items() if entry["kind"] == "special"]
    if unsupported:
        raise ValueError("Unsupported changed paths: " + ", ".join(unsupported[:5]))
    before = {name: _entry(destination / name) for name in paths}
    parent_paths = {parent for name in paths for parent in (destination / name).parents
                    if parent != destination and destination in parent.parents}
    absent_parents = {parent for parent in parent_paths if not parent.exists()}
    base_entries = {name: _base_entry(source, base, name) for name in paths}
    conflicts = [name for name in paths if before[name] != base_entries[name] and before[name] != desired[name]
                 and (accepted is None or before[name] != accepted.get(name))]
    if conflicts:
        raise ValueError("Delivery would overwrite conflicting checkout changes: " + ", ".join(conflicts[:10]))
    dirty = _git(destination, "status", "--porcelain", "--untracked-files=all")
    if dirty and accepted is None:
        raise ValueError("The destination has local changes; move them aside before changing workspace")
    index_path = Path(_git(destination, "rev-parse", "--git-path", "index"))
    if not index_path.is_absolute():
        index_path = destination / index_path
    index_before = index_path.read_bytes() if index_path.exists() else None
    staged = _git(source, "diff", "--cached", "--binary", "--full-index", base, "--", text=False)

    delivery_id = delivery_id or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
    backup = Path(backup_root) / delivery_id
    files = backup / "files"
    backup_files = {name: files / hashlib.sha256(os.fsencode(name)).hexdigest() for name in paths}
    backup.mkdir(parents=True, mode=0o700)
    manifest = {"id": delivery_id, "createdAt": time.time(), "source": str(source),
                "destination": str(destination), "branch": branch, "destinationHead": destination_head,
                "baseCommit": base, "phase": "preparing", "stagedHash": hashlib.sha256(staged).hexdigest(),
                "paths": [{"path": name, "before": before[name], "desired": desired[name],
                           "backupObject": str(backup_files[name].relative_to(backup)) if before[name]["kind"] != "missing" else None}
                          for name in paths]}
    _write_manifest(backup, manifest)
    manifest.update(indexPath=str(index_path), indexExisted=index_before is not None,
                    absentParents=[str(p) for p in absent_parents])
    if index_before is not None:
        (backup / "index").write_bytes(index_before)
    _write_manifest(backup, manifest)
    for name in paths:
        _backup_entry(destination / name, backup_files[name], before[name])
    mutated = False
    try:
        # Recheck after backup to close the validation/write race window.
        changed = [name for name in paths if _entry(destination / name) != before[name]]
        if changed:
            raise ValueError("Checkout changed while the delivery was being prepared: " + ", ".join(changed[:10]))
        current_branch = _git(destination, "rev-parse", "--abbrev-ref", "HEAD")
        if ((current_branch if current_branch != "HEAD" else None) != branch
                or _git(destination, "rev-parse", "HEAD") != destination_head):
            raise ValueError("The checkout branch or commit changed while the delivery was being prepared")
        manifest["phase"] = "applying"
        _write_manifest(backup, manifest)
        for name in _ordered(paths, desired):
            mutated = True
            _copy_entry(source / name, destination / name, desired[name])
        if staged:
            # Replace the destination index through a temporary Git index. This
            # preserves staged/unstaged separation without reset or checkout.
            index_env = dict(os.environ, GIT_INDEX_FILE=str(backup / 'new-index'))
            subprocess.run(['git', '-C', str(destination), 'read-tree', base], env=index_env, check=True, capture_output=True)
            applied = subprocess.run(["git", "-C", str(destination), "apply", "--cached", "--binary", "-"],
                                     input=staged, capture_output=True, env=index_env)
            if applied.returncode:
                raise ValueError("Staged changes could not be transferred")
            _atomic_copy(backup / 'new-index', index_path)
        elif accepted is not None:
            index_env = dict(os.environ, GIT_INDEX_FILE=str(backup / 'new-index'))
            subprocess.run(['git', '-C', str(destination), 'read-tree', base], env=index_env, check=True, capture_output=True)
            _atomic_copy(backup / 'new-index', index_path)
        failed = [name for name in paths if _entry(destination / name) != desired[name]]
        if failed:
            raise ValueError("Delivered files did not match the agent workspace: " + ", ".join(failed[:10]))
        current_branch = _git(destination, "rev-parse", "--abbrev-ref", "HEAD")
        if ((current_branch if current_branch != "HEAD" else None) != branch
                or _git(destination, "rev-parse", "HEAD") != destination_head):
            raise ValueError("The checkout branch or commit changed during delivery")
    except Exception:
        if mutated:
            rollback({'backup': str(backup)})
        raise
    return {"id": delivery_id, "source": str(source), "destination": str(destination),
            "branch": branch, "baseCommit": base, "backup": str(backup), "paths": paths}


def rollback(result):
    """Restore the destination if provider reconfiguration fails after delivery."""
    backup = Path(result['backup'])
    if not (backup / 'manifest.json').exists():
        return
    manifest = json.loads((backup / 'manifest.json').read_text())
    if manifest.get('phase') == 'preparing':
        return
    destination = Path(manifest['destination'])
    entries = {entry['path']: entry for entry in manifest['paths']}
    for name, entry in entries.items():
        if _entry(destination / name) not in (entry['before'], entry['desired']):
            raise RuntimeError('Workspace changed externally; recovery backup retained: ' + str(backup))
    for name in _ordered(entries, {n: e['before'] for n, e in entries.items()}):
        entry = entries[name]
        obj = backup / entry['backupObject'] if entry['backupObject'] else backup / 'absent'
        _restore_entry(obj, destination / name, entry['before'])
    index = Path(manifest['indexPath'])
    if manifest['indexExisted']:
        index.write_bytes((backup / 'index').read_bytes())
    else:
        index.unlink(missing_ok=True)
    for parent in sorted(manifest['absentParents'], key=len, reverse=True):
        try:
            Path(parent).rmdir()
        except OSError:
            pass
