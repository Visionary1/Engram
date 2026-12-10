"""Publish verified, immutable local generations for local vaults."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import uuid
from pathlib import Path

TZ = dt.timezone.utc
DEFAULT_BACKUP_ROOT = Path(os.environ.get("ENGRAM_BACKUP_ROOT", Path.home() / "Documents" / "Memory-Backups")).expanduser()
DEFAULT_MEMORY_ROOT = Path(os.environ.get("ENGRAM_MEMORY_ROOT", Path.home() / "Memory")).expanduser()
DEFAULT_REPOS = {name: DEFAULT_MEMORY_ROOT / dirname for name, dirname in (
    ("personal", "personal"), ("work", "work"), ("engram-engine", ".engram"))}
VAULT_NAMES = ("personal", "work")
TAR = "uncommitted-inbox.tar.gz"
CURRENT = "CURRENT.json"
GENERATION = re.compile(r"\d{4}-\d{2}-\d{2}-[a-f0-9]{32}")
HEX = re.compile(r"[a-f0-9]{64}")
MAX_AGE_HOURS = 48  # Two opportunities for a daily backup before waking the operator.


@contextlib.contextmanager
def _directory(path: Path, *, create: bool = False):
    path = path.absolute()
    if ".." in path.parts:
        raise ValueError("Unexpected parent traversal")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read(path: Path) -> bytes:
    with _directory(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f"Expected regular file: {path}")
            return stream.read()


def _json(path: Path) -> dict:
    data = json.loads(_read(path))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object: {path}")
    return data


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args],
                          check=True, capture_output=True, text=True).stdout.rstrip("\n")


def _snapshot(repos: dict[str, Path]) -> tuple[dict[str, str], dict[str, bytes]]:
    if repos.keys() != DEFAULT_REPOS.keys():
        raise ValueError("Expected both vaults and the engine")
    heads = {}
    inbox = {}
    for name, repo in repos.items():
        with _directory(repo / ".git"):
            heads[name] = _git(repo, "rev-parse", "HEAD")
        status = _git(repo, "status", "--porcelain=v1", "-z", "-uall")
        for entry in filter(None, status.split("\0")):
            if name not in VAULT_NAMES or not re.fullmatch(r"\?\? captures/inbox/[^/]+\.json", entry):
                raise RuntimeError(f"Uncommitted changes outside the pending inbox: {name}")
        if name not in VAULT_NAMES:
            continue
        path = repo / "captures/inbox"
        try:
            with _directory(path) as fd:
                for filename in sorted(os.listdir(fd)):
                    mode = os.stat(filename, dir_fd=fd, follow_symlinks=False).st_mode
                    if stat.S_ISLNK(mode):
                        raise ValueError(f"Symlink under inbox: {name}/{filename}")
                    if filename.endswith(".json"):
                        key = f"{name}/captures/inbox/{filename}"
                        inbox[key] = _read(path / filename)
        except FileNotFoundError:
            # A missing empty inbox is valid. A disappearing file requires a retry.
            if path.exists():
                raise
    return heads, inbox


def _build(stage: Path, repos: dict[str, Path]) -> dict:
    for attempt in range(3):
        try:
            heads, inbox = _snapshot(repos)
            bundles = {}
            for name, repo in repos.items():
                target = stage / f"{name}.bundle"
                target.unlink(missing_ok=True)
                _git(repo, "bundle", "create", str(target), "--all")
                advertised = _git(repo, "bundle", "list-heads", str(target), "HEAD")
                bundles[name] = {"bundle_file": target.name, "bundle_sha256": _digest(_read(target)),
                                 "head_sha": heads[name]}
                if advertised != heads[name] + " HEAD":
                    break
            else:
                if (heads, inbox) == _snapshot(repos):
                    break
        except FileNotFoundError:
            if attempt == 2:
                raise
    else:
        raise RuntimeError("Source changed during all three backup attempts")

    with tarfile.open(stage / TAR, "w:gz") as archive:
        for key, data in inbox.items():
            info = tarfile.TarInfo(key)
            info.size = len(data)
            info.mode = 0o600
            archive.addfile(info, io.BytesIO(data))
    return {"schema_version": 2, "created_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "repos": bundles, "inbox_tar": TAR, "inbox_tar_sha256": _digest(_read(stage / TAR)),
            "inbox_files": [{"rel_path": key, "bytes": len(data), "sha256": _digest(data)}
                            for key, data in sorted(inbox.items())]}


def _inbox_name(name: str) -> bool:
    return isinstance(name, str) and bool(re.fullmatch(r"(personal|work)/captures/inbox/[^/\\\x00]+\.json", name))


def _validate_manifest(m: dict) -> None:
    if not isinstance(m, dict) or m.get("schema_version") not in (1, 2) or not isinstance(m.get("repos"), dict) or m["repos"].keys() != DEFAULT_REPOS.keys():
        raise ValueError("Invalid manifest repository set or schema")
    for name, meta in m["repos"].items():
        if (not isinstance(meta, dict) or meta.get("bundle_file") != name + ".bundle"
                or not HEX.fullmatch(str(meta.get("bundle_sha256")))
                or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", str(meta.get("head_sha")))):
            raise ValueError(f"Invalid bundle metadata: {name}")
    if m.get("inbox_tar") != TAR or not HEX.fullmatch(str(m.get("inbox_tar_sha256"))):
        raise ValueError("Invalid inbox archive metadata")
    entries = m.get("inbox_files")
    if not isinstance(entries, list):
        raise ValueError("Invalid inbox inventory")
    names = set()
    for item in entries:
        if (not isinstance(item, dict) or not _inbox_name(item.get("rel_path"))
                or not HEX.fullmatch(str(item.get("sha256"))) or type(item.get("bytes")) is not int
                or item["bytes"] < 0 or item["rel_path"] in names):
            raise ValueError("Invalid inbox file metadata")
        names.add(item["rel_path"])


def _read_pointer(root: Path) -> dict:
    pointer = _json(root / CURRENT)
    if pointer.get("schema_version") != 2 or not HEX.fullmatch(str(pointer.get("manifest_sha256"))):
        raise ValueError("Invalid generation pointer")
    for key in ("current", "previous"):
        ref = pointer.get(key)
        if key == "previous" and ref in (None, "legacy-latest"):
            continue
        if not isinstance(ref, str) or not GENERATION.fullmatch(ref):
            raise ValueError("Invalid generation reference")
    return pointer


def _restored_cli(engine: Path, vault: Path, *command: str) -> dict:
    launcher = ("import runpy,sys;sys.path.insert(0,sys.argv.pop(1));"
                "runpy.run_module('engram',run_name='__main__')")
    args = [sys.executable, "-I", "-B", "-S", "-c", launcher, str(engine),
            "--vault", str(vault), "--no-embed", *command]
    proc = subprocess.run(args, cwd=engine.parent, capture_output=True, text=True)
    if proc.returncode:
        raise ValueError(f"Restored {vault.name} {command[0]} failed: {(proc.stderr or proc.stdout)[-1200:]}")
    return json.loads(proc.stdout)


def verify_restore(backup_dir: Path, *, follow_current: bool = True) -> dict:
    # Legacy latest/ remains a complete frozen snapshot after the first upgrade.
    expected_digest = None
    if follow_current and backup_dir.name == "latest":
        if os.path.lexists(backup_dir):
            with _directory(backup_dir):
                pass
        try:
            pointer = _read_pointer(backup_dir.parent)
        except FileNotFoundError:
            pass
        else:
            expected_digest = pointer["manifest_sha256"]
            backup_dir = backup_dir.parent / "generations" / pointer["current"]
    raw = _read(backup_dir / "manifest.json")
    if expected_digest and _digest(raw) != expected_digest:
        raise ValueError("Manifest checksum mismatch")
    m = json.loads(raw)
    _validate_manifest(m)
    with tempfile.TemporaryDirectory(prefix="engram-restore-") as tmp:
        root = Path(tmp).resolve()
        restored = {}
        for name, meta in m["repos"].items():
            bundle = root / meta["bundle_file"]
            data = _read(backup_dir / bundle.name)
            if _digest(data) != meta["bundle_sha256"]:
                raise ValueError(f"Bundle checksum mismatch: {name}")
            bundle.write_bytes(data)
            _git(root, "clone", "--quiet", "--", str(bundle), name)
            if _git(root / name, "rev-parse", "HEAD") != meta["head_sha"]:
                raise ValueError(f"Restored HEAD mismatch: {name}")
            _git(root / name, "fsck", "--full", "--no-progress")
            restored[name] = meta["head_sha"]
        for name in restored:
            _check_tree(root / name)
        payload = _read(backup_dir / TAR)
        if _digest(payload) != m["inbox_tar_sha256"]:
            raise ValueError("Inbox archive checksum mismatch")
        expected = {i["rel_path"]: i for i in m["inbox_files"]}
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
            for member in archive:
                item = expected.pop(member.name, None)
                if item is None or not member.isfile() or member.size != item["bytes"]:
                    raise ValueError("Unexpected inbox archive member")
                data = archive.extractfile(member).read()
                if _digest(data) != item["sha256"]:
                    raise ValueError("Inbox member checksum mismatch")
                dest = root / member.name
                with _directory(dest.parent, create=True) as parent:
                    fd = os.open(dest.name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 mode=0o600, dir_fd=parent)
                    with os.fdopen(fd, "wb") as out:
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            raise ValueError("Invalid inbox restore target")
                        out.truncate(0)
                        out.write(data)
        if expected:
            raise ValueError("Missing archived captures")
        # Only execute engine commits in the trusted installation's history.
        # Isolated Python ignores vault-local modules and disables site initialization.
        checkout = Path(__file__).resolve().parents[1]
        trusted_engine = checkout if (checkout / ".git").is_dir() else DEFAULT_REPOS["engram-engine"]
        with _directory(trusted_engine / ".git"):
            _git(trusted_engine, "cat-file", "-e", "HEAD:engram/backup.py")
        _git(trusted_engine, "merge-base", "--is-ancestor", restored["engram-engine"], "HEAD")
        checks = {}
        for name in VAULT_NAMES:
            indexed = _restored_cli(root / "engram-engine", root / name, "reindex", "--rebuild")
            lint = _restored_cli(root / "engram-engine", root / name, "lint")
            if indexed["scan_errors"] or lint["error_count"]:
                raise ValueError(f"Restored {name}: scan or lint errors")
            checks[name] = {key: indexed[key] for key in ("docs", "pending_captures")}
    return {"restore_verified": True, "repos": restored, "vaults": checks,
            "inbox_files_verified": len(m["inbox_files"])}


def _write_new(path: Path, data: bytes) -> None:
    with _directory(path.parent) as parent:
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())


def _check_tree(path: Path) -> None:
    with _directory(path) as parent:
        for name in os.listdir(parent):
            mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                _check_tree(path / name)
            elif not stat.S_ISREG(mode):
                raise ValueError(f"Unexpected link or special file: {path / name}")


def _replace_pointer(root: Path, root_fd: int, pointer: dict) -> None:
    tmp = ".current-" + uuid.uuid4().hex
    try:
        _write_new(root / tmp, json.dumps(pointer).encode())
        os.replace(tmp, CURRENT, src_dir_fd=root_fd, dst_dir_fd=root_fd)
    finally:
        try:
            os.unlink(tmp, dir_fd=root_fd)
        except FileNotFoundError:
            pass


def verify_latest(root: Path) -> dict:
    with _directory(root) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        result = verify_restore(root / "latest")
        try:
            pointer = _read_pointer(root)
        except FileNotFoundError:  # Legacy backup, before generation pointers.
            return result
        pointer["last_restore_verified_at_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
        _replace_pointer(root, fd, pointer)
        os.fsync(fd)
        return result


def _checked_inventory(gen_dir: Path, expected_digest: str) -> dict:
    raw = _read(gen_dir / "manifest.json")
    if _digest(raw) != expected_digest:
        raise ValueError("Manifest checksum mismatch")
    m = json.loads(raw)
    _validate_manifest(m)
    for name, meta in m["repos"].items():
        if _digest(_read(gen_dir / meta["bundle_file"])) != meta["bundle_sha256"]:
            raise ValueError(f"Bundle checksum mismatch: {name}")
    if _digest(_read(gen_dir / m["inbox_tar"])) != m["inbox_tar_sha256"]:
        raise ValueError("Inbox archive checksum mismatch")
    return m


def _previous_generation(root: Path) -> str | None:
    generations = root / "generations"
    try:
        pointer = _read_pointer(root)
    except (FileNotFoundError, ValueError):
        pointer = None

    rejected = None
    candidates = []
    if pointer is not None:
        rejected = pointer["current"]
        try:
            _checked_inventory(generations / rejected, pointer["manifest_sha256"])
        except (FileNotFoundError, ValueError):
            pass
        else:
            return rejected
        if pointer.get("previous"):
            candidates.append(pointer["previous"])

    # The pointer or its payloads can arrive separately during replication. Preserve
    # a recoverable predecessor even when publishing a repair generation.
    snapshots = sorted((p for p in generations.iterdir() if GENERATION.fullmatch(p.name) and p.is_dir()),
                       key=lambda p: p.stat().st_mtime_ns, reverse=True)
    candidates.extend(p.name for p in snapshots)
    candidates.append("legacy-latest")
    for name in dict.fromkeys(candidates):
        if name == rejected:
            continue
        path = root / "latest" if name == "legacy-latest" else generations / name
        try:
            verify_restore(path, follow_current=False)
        except (FileNotFoundError, ValueError, subprocess.CalledProcessError, tarfile.TarError):
            continue
        return name
    return None


def create_backup(backup_root: Path, repos: dict[str, Path], *, keep_days: int = 14) -> dict:
    now = dt.datetime.now(TZ)
    generation = now.date().isoformat() + "-" + uuid.uuid4().hex
    generations = backup_root / "generations"
    with _directory(backup_root, create=True) as root_fd, _directory(generations, create=True) as gens_fd:
        fcntl.flock(root_fd, fcntl.LOCK_EX)
        _check_tree(generations)
        for legacy in ("latest", "daily"):
            if os.path.lexists(backup_root / legacy):
                _check_tree(backup_root / legacy)
        previous = _previous_generation(backup_root)
        stage = generations / (".staging-" + generation)
        os.mkdir(stage.name, mode=0o700, dir_fd=gens_fd)
        renamed = published = False
        try:
            m = _build(stage, repos)
            manifest = stage / "manifest.json"
            _write_new(manifest, json.dumps(m, ensure_ascii=False).encode())
            restore = verify_restore(stage)
            verified_at = dt.datetime.now(dt.timezone.utc).isoformat()
            pointer = {"schema_version": 2, "current": generation, "previous": previous,
                       "last_restore_verified_at_utc": verified_at,
                       "manifest_sha256": _digest(_read(manifest))}
            with _directory(stage) as stage_fd:
                for filename in os.listdir(stage_fd):
                    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=stage_fd)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                os.fsync(stage_fd)
            os.rename(stage.name, generation, src_dir_fd=gens_fd, dst_dir_fd=gens_fd)
            renamed = True
            os.fsync(gens_fd)
            _replace_pointer(backup_root, root_fd, pointer)
            published = True
            os.fsync(root_fd)
        finally:
            if renamed and not published:
                shutil.rmtree(generation, dir_fd=gens_fd)
            if stage.exists():
                shutil.rmtree(stage.name, dir_fd=gens_fd)
        if keep_days > 0:
            cutoff = now.date() - dt.timedelta(days=keep_days)
            for name in os.listdir(gens_fd):
                if name in (previous, generation) or not GENERATION.fullmatch(name):
                    continue
                try:
                    day = dt.date.fromisoformat(name[:10])
                except ValueError:
                    continue
                mode = os.stat(name, dir_fd=gens_fd, follow_symlinks=False).st_mode
                if day < cutoff and stat.S_ISDIR(mode):
                    shutil.rmtree(name, dir_fd=gens_fd)
    return {"status": "ok", "generation": generation, "previous": previous, "restore": restore}


def backup_health(root: Path, now: dt.datetime) -> dict:
    ages = {"backup_age_hours": None, "restore_age_hours": None}
    try:
        pointer = _read_pointer(root)
        gen_dir = root / "generations" / pointer["current"]
        m = _checked_inventory(gen_dir, pointer["manifest_sha256"])
        for label, timestamp in (("backup_age_hours", m["created_at_utc"]),
                                 ("restore_age_hours", pointer["last_restore_verified_at_utc"])):
            age = (now - dt.datetime.fromisoformat(timestamp)).total_seconds() / 3600
            if age < 0:
                raise ValueError("Future backup timestamp")
            ages[label] = round(age, 1)
            if age > MAX_AGE_HOURS:
                raise ValueError(f"{label} exceeds {MAX_AGE_HOURS} hours")
    except (OSError, TypeError, KeyError, ValueError, AttributeError) as exc:
        return {**ages, "backup_error": str(exc)}
    return {**ages, "backup_error": None}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
    parser.add_argument("--keep-days", type=int, default=14)
    parser.add_argument("--verify-restore", action="store_true", help="Every new generation is restore-tested before publication")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args(argv)
    root = args.backup_root.expanduser()
    if args.verify_only:
        out = {"restore": verify_latest(root)}
    else:
        result = create_backup(root, DEFAULT_REPOS, keep_days=args.keep_days)
        result["backup_root"] = str(root)
        result["latest_dir"] = str(root / "generations" / result["generation"])
        out = {"backup": result}
        if args.verify_restore:
            out["restore"] = result["restore"]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
