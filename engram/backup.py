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
TAR = "uncommitted-fresh-traces.tar.gz"
CURRENT = "CURRENT.json"
MANIFEST_VERSION = 3
# The last reviewed reader for manifest formats 1 and 2, from this distribution's Git history.
PREVIOUS_READER_REVISION = "8f7f70139f9bc66a969b49b89011bfb453270a88"
PREVIOUS_READER_SHA256 = "8b714521dba38a2dec80a0bc59ac32485b2048500030975a51a037e31ea4db63"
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
    return subprocess.run(["git", "--no-replace-objects", "--no-optional-locks", "-C", str(repo), *args],
                          check=True, capture_output=True, text=True).stdout.rstrip("\n")


def _snapshot(repos: dict[str, Path]) -> tuple[dict[str, str], dict[str, bytes]]:
    if repos.keys() != DEFAULT_REPOS.keys():
        raise ValueError("Expected both vaults and the engine")
    heads = {}
    fresh = {}
    for name, repo in repos.items():
        with _directory(repo / ".git"):
            heads[name] = _git(repo, "rev-parse", "HEAD")
        status = _git(repo, "status", "--porcelain=v1", "-z", "-uall")
        for entry in filter(None, status.split("\0")):
            if name not in VAULT_NAMES or not re.fullmatch(r"\?\? traces/fresh/[^/]+\.json", entry):
                raise RuntimeError(f"Uncommitted changes outside the fresh traces directory: {name}")
        if name not in VAULT_NAMES:
            continue
        path = repo / "traces/fresh"
        try:
            with _directory(path) as fd:
                for filename in sorted(os.listdir(fd)):
                    mode = os.stat(filename, dir_fd=fd, follow_symlinks=False).st_mode
                    if stat.S_ISLNK(mode):
                        raise ValueError(f"Symlink under fresh: {name}/{filename}")
                    if filename.endswith(".json"):
                        key = f"{name}/traces/fresh/{filename}"
                        fresh[key] = _read(path / filename)
        except FileNotFoundError:
            # A missing empty fresh is valid. A disappearing file requires a retry.
            if path.exists():
                raise
    return heads, fresh


def preflight_error(repos: dict[str, Path]) -> str | None:
    """Validate current backup inputs without staging or publishing a generation."""
    try:
        _snapshot(repos)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        # A gate may inspect the other vault. Never forward paths or raw Git errors.
        for name in DEFAULT_REPOS:
            if str(exc) == f"Uncommitted changes outside the fresh traces directory: {name}":
                return f"{name}: uncommitted changes"
        return f"backup input unavailable ({type(exc).__name__})"
    return None


def _build(stage: Path, repos: dict[str, Path]) -> dict:
    for attempt in range(3):
        try:
            heads, fresh = _snapshot(repos)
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
                if (heads, fresh) == _snapshot(repos):
                    break
        except FileNotFoundError:
            if attempt == 2:
                raise
    else:
        raise RuntimeError("Source changed during all three backup attempts")

    with tarfile.open(stage / TAR, "w:gz") as archive:
        for key, data in fresh.items():
            info = tarfile.TarInfo(key)
            info.size = len(data)
            info.mode = 0o600
            archive.addfile(info, io.BytesIO(data))
    return {"schema_version": MANIFEST_VERSION, "created_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "repos": bundles, "fresh_traces_tar": TAR, "fresh_traces_tar_sha256": _digest(_read(stage / TAR)),
            "fresh_traces_files": [{"rel_path": key, "bytes": len(data), "sha256": _digest(data)}
                            for key, data in sorted(fresh.items())]}


def _fresh_name(name: str) -> bool:
    return isinstance(name, str) and bool(re.fullmatch(r"(personal|work)/traces/fresh/[^/\\\x00]+\.json", name))


def _validate_repositories(m: dict) -> None:
    if not isinstance(m, dict) or not isinstance(m.get("repos"), dict) or m["repos"].keys() != DEFAULT_REPOS.keys():
        raise ValueError("Invalid manifest repository set or schema")
    for name, meta in m["repos"].items():
        if (not isinstance(meta, dict) or meta.get("bundle_file") != name + ".bundle"
                or not HEX.fullmatch(str(meta.get("bundle_sha256")))
                or not isinstance(meta.get("head_sha"), str)
                or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", meta["head_sha"])):
            raise ValueError(f"Invalid bundle metadata: {name}")


def _validate_manifest(m: dict) -> None:
    _validate_repositories(m)
    if type(m.get("schema_version")) is not int or m["schema_version"] != MANIFEST_VERSION:
        raise ValueError("Invalid manifest schema")
    if m.get("fresh_traces_tar") != TAR or not HEX.fullmatch(str(m.get("fresh_traces_tar_sha256"))):
        raise ValueError("Invalid fresh archive metadata")
    entries = m.get("fresh_traces_files")
    if not isinstance(entries, list):
        raise ValueError("Invalid fresh inventory")
    names = set()
    for item in entries:
        if (not isinstance(item, dict) or not _fresh_name(item.get("rel_path"))
                or not HEX.fullmatch(str(item.get("sha256"))) or type(item.get("bytes")) is not int
                or item["bytes"] < 0 or item["rel_path"] in names):
            raise ValueError("Invalid fresh file metadata")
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


def _trusted_checkout() -> Path:
    checkout = Path(__file__).resolve().parents[1]
    checkout = checkout if (checkout / ".git").is_dir() else DEFAULT_REPOS["engram-engine"]
    with _directory(checkout / ".git"):
        _git(checkout, "cat-file", "-e", "HEAD:engram/backup.py")
    return checkout


def _trust_head(checkout: Path, head: str) -> None:
    try:
        _git(checkout, "merge-base", "--is-ancestor", head, "HEAD")
    except subprocess.CalledProcessError as exc:
        raise ValueError("Backup engine is outside the trusted installation history") from exc


class PreviousReaderUnavailable(RuntimeError):
    """Keep older generations intact until the trusted reader can verify them."""


def _previous_generation_check(directory: Path, raw: bytes, manifest: dict, *, restore: bool) -> dict:
    # Read only source pinned by the installation. Neither the manifest nor its bundles
    # choose the reader. The recorded engine is trusted separately before its CLI can run.
    _validate_repositories(manifest)
    checkout = _trusted_checkout()
    try:
        _git(checkout, "merge-base", "--is-ancestor", PREVIOUS_READER_REVISION, "HEAD")
        source = subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(checkout), "show", PREVIOUS_READER_REVISION + ":engram/backup.py"],
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as exc:
        raise PreviousReaderUnavailable("Previous backup reader unavailable; restore the trusted checkout's full Git history") from exc
    if _digest(source) != PREVIOUS_READER_SHA256:
        raise PreviousReaderUnavailable("Previous backup reader checksum mismatch")
    _trust_head(checkout, manifest["repos"]["engram-engine"]["head_sha"])
    filename = str(checkout / "engram" / "backup.py")
    reader = {"__name__": "previous_backup_reader", "__file__": filename}
    exec(compile(source, filename, "exec"), reader)
    reader["_git"] = _git
    reader["_read"] = lambda p: raw if p == directory / "manifest.json" else _read(p)
    if not restore:
        reader["_checked_inventory"](directory, _digest(raw))
        return {"created_at_utc": manifest["created_at_utc"]}
    verified = reader["verify_restore"](directory, follow_current=False)
    return {"restore_verified": verified["restore_verified"], "repos": verified["repos"],
            "manifest_schema": manifest["schema_version"]}


def _previous_format(manifest: dict) -> bool:
    return isinstance(manifest, dict) and type(manifest.get("schema_version")) is int and manifest["schema_version"] in (1, 2)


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
    if _previous_format(m):
        return _previous_generation_check(backup_dir, raw, m, restore=True)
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
        if _digest(payload) != m["fresh_traces_tar_sha256"]:
            raise ValueError("Fresh archive checksum mismatch")
        expected = {i["rel_path"]: i for i in m["fresh_traces_files"]}
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
            for member in archive:
                item = expected.pop(member.name, None)
                if item is None or not member.isfile() or member.size != item["bytes"]:
                    raise ValueError("Unexpected fresh archive member")
                data = archive.extractfile(member).read()
                if _digest(data) != item["sha256"]:
                    raise ValueError("Fresh member checksum mismatch")
                dest = root / member.name
                with _directory(dest.parent, create=True) as parent:
                    fd = os.open(dest.name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 mode=0o600, dir_fd=parent)
                    with os.fdopen(fd, "wb") as out:
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            raise ValueError("Invalid fresh restore target")
                        out.truncate(0)
                        out.write(data)
        if expected:
            raise ValueError("Missing archived traces")
        # Only execute engine commits in the trusted installation's history.
        # Isolated Python ignores vault-local modules and disables site initialization.
        _trust_head(_trusted_checkout(), restored["engram-engine"])
        checks = {}
        for name in VAULT_NAMES:
            indexed = _restored_cli(root / "engram-engine", root / name, "reindex", "--rebuild")
            lint = _restored_cli(root / "engram-engine", root / name, "lint")
            if indexed["scan_errors"] or lint["error_count"]:
                raise ValueError(f"Restored {name}: scan or lint errors")
            checks[name] = {key: indexed[key] for key in ("total_memories", "fresh_traces")}
    return {"restore_verified": True, "repos": restored, "vaults": checks,
            "fresh_traces_files_verified": len(m["fresh_traces_files"])}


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
    if _previous_format(m):
        return _previous_generation_check(gen_dir, raw, m, restore=False)
    _validate_manifest(m)
    for name, meta in m["repos"].items():
        if _digest(_read(gen_dir / meta["bundle_file"])) != meta["bundle_sha256"]:
            raise ValueError(f"Bundle checksum mismatch: {name}")
    if _digest(_read(gen_dir / m["fresh_traces_tar"])) != m["fresh_traces_tar_sha256"]:
        raise ValueError("Fresh archive checksum mismatch")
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
    except (OSError, TypeError, KeyError, ValueError, AttributeError, PreviousReaderUnavailable, subprocess.CalledProcessError) as exc:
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
