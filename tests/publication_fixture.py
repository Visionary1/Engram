"""A synthetic external writer for the vault publication and rollback tests."""
from contextlib import ExitStack
from pathlib import Path
import json
import os
import shutil
import stat
import tempfile

from engram.vault import (
    MIGRATION_MARKER, MigrationRecoveryRequired, VaultBoundaryError, init_vault,
    open_vault_dir, vault_generation_lock, write_map,
)
from engram.lint import lint_vault


MANAGED_TARGETS = (
    "nodes", "models", "archive", "captures/processed/imported-sessions", "HORIZON.md", "MAP.md",
)


def _entry_mode(parent_fd: int, name: str) -> int | None:
    try:
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None


def _guard_destination(dst: Path, allow_overwrite: bool) -> None:
    for target in MANAGED_TARGETS:
        path = dst / target
        try:
            with open_vault_dir(dst, path.parent) as fd:
                mode = _entry_mode(fd, path.name)
        except FileNotFoundError:
            continue
        if mode is None:
            continue
        if stat.S_ISLNK(mode):
            raise VaultBoundaryError(f"Migration target is a symlink: {target}")
        if allow_overwrite:
            continue
        if stat.S_ISDIR(mode):
            with open_vault_dir(dst, path) as fd:
                if not os.listdir(fd):
                    continue
        raise FileExistsError(f"Migration would replace data at {path}. Use --allow-overwrite to replace it.")


def _apply_stage(stage: Path, dst: Path, *, init_git: bool, allow_overwrite: bool) -> dict[str, str]:
    """Move managed entries, retaining every displaced entry until the last move succeeds."""
    installed: list[tuple[int, str, Path]] = []
    displaced: list[tuple[int, str, str]] = []
    made_dirs: list[tuple[int, str]] = []

    with ExitStack() as stack:
        root_fd = stack.enter_context(vault_generation_lock(dst, exclusive=True))
        _guard_destination(dst, allow_overwrite)
        parents = {Path("."): root_fd}
        backup = Path(tempfile.mkdtemp(dir=dst.parent, prefix=".engram-migration-backup-"))
        backup_fd = stack.enter_context(open_vault_dir(backup, backup))
        marked = False
        try:
            # Link the completed recovery record without replacing an existing file.
            with (backup / "recovery.json").open("x", encoding="utf-8") as record:
                json.dump({"destination": str(dst.absolute()), "backup": str(backup.absolute())}, record)
                record.write("\n")
                record.flush()
                os.fsync(record.fileno())
            os.link("recovery.json", MIGRATION_MARKER, src_dir_fd=backup_fd, dst_dir_fd=root_fd)
            marked = True
            os.fsync(root_fd)
            # Keep parent descriptors for both publication and rollback.
            for rel in map(Path, ("captures", "captures/processed")):
                parent_fd = parents[rel.parent]
                try:
                    os.mkdir(rel.name, dir_fd=parent_fd)
                    made_dirs.append((parent_fd, rel.name))
                except FileExistsError:
                    pass
                parents[rel] = stack.enter_context(open_vault_dir(dst, dst / rel))

            # Preserve independent data such as incoming captures, the index and Git history.
            extras = [".index", ".gitignore", "captures/inbox"]
            if init_git:
                extras.append(".git")
            additions = []
            for target in extras:
                rel = Path(target)
                mode = _entry_mode(parents[rel.parent], rel.name)
                if mode is None:
                    additions.append(target)
                elif stat.S_ISLNK(mode):
                    raise VaultBoundaryError(f"Migration target is a symlink: {target}")
                elif rel.name == ".gitignore" and not stat.S_ISREG(mode):
                    raise OSError(f"Expected regular file: {target}")
                elif rel.name in (".index", "inbox") and not stat.S_ISDIR(mode):
                    raise NotADirectoryError(target)

            for target in (*MANAGED_TARGETS, *additions):
                rel = Path(target)
                parent_fd = parents[rel.parent]
                mode = _entry_mode(parent_fd, rel.name)
                if mode is not None:
                    backup_name = target.replace("/", "__")
                    os.rename(rel.name, backup_name, src_dir_fd=parent_fd, dst_dir_fd=backup_fd)
                    displaced.append((parent_fd, rel.name, backup_name))
                source = stage / rel
                if source.exists():
                    os.rename(source, rel.name, dst_dir_fd=parent_fd)
                    installed.append((parent_fd, rel.name, source))
            # Readers can use this generation once every entry has arrived.
            os.unlink(MIGRATION_MARKER, dir_fd=root_fd)
        except BaseException as failure:
            # If storage also fails during restoration, leave the originals available for recovery.
            failures = []
            for parent_fd, name, source in reversed(installed):
                try:
                    os.rename(name, source, src_dir_fd=parent_fd)
                except OSError as exc:
                    failures.append(exc)
            for parent_fd, name, backup_name in reversed(displaced):
                try:
                    os.rename(backup_name, name, src_dir_fd=backup_fd, dst_dir_fd=parent_fd)
                except OSError as exc:
                    failures.append(exc)
            for parent_fd, name in reversed(made_dirs):
                try:
                    os.rmdir(name, dir_fd=parent_fd)
                except OSError as exc:
                    failures.append(exc)
            if failures:
                raise MigrationRecoveryRequired(
                    f"Migration rollback incomplete. Retained backup at {backup}. "
                    f"Recovery marker at {dst / MIGRATION_MARKER}: {failures}"
                ) from failure
            if marked:
                try:
                    os.unlink(MIGRATION_MARKER, dir_fd=root_fd)
                except OSError as exc:
                    raise MigrationRecoveryRequired(
                        f"Destination restored but recovery marker remains at {dst / MIGRATION_MARKER}. "
                        f"Retained backup at {backup}: {exc}"
                    ) from failure
            try:
                shutil.rmtree(backup)
            except OSError as exc:
                failure.add_note(f"Restored destination. Could not remove backup directory {backup}: {exc}")
            raise

    # The complete generation is now visible. Cleanup cannot undo publication.
    try:
        shutil.rmtree(backup)
    except OSError as exc:
        return {"cleanup_warning": f"Could not finish backup cleanup: {exc}", "retained_backup": str(backup)}
    return {}


def _write_horizon(stage):
    (stage / "HORIZON.md").write_text("# Horizon\n")


def migrate(source, destination, *, init_git=False, allow_overwrite=False):
    # Only synthetic Markdown inputs and JSONL sessions belong to this fixture.
    with open_vault_dir(source, source):
        pass
    files = {}
    for bucket, suffix in (("entities", ".md"), ("decisions", ".md"), ("sessions", ".jsonl")):
        directory = source / bucket
        if directory.is_dir():
            files[bucket] = sorted(p for p in directory.iterdir() if p.suffix == suffix)
    if not files.get("entities"):
        raise ValueError("No fixture documents")
    if destination.exists():
        with vault_generation_lock(destination):
            _guard_destination(destination, allow_overwrite)
    directory = Path(tempfile.mkdtemp(prefix=".engram-migrate-", dir=destination.parent))
    applied = False
    result = {}
    try:
        stage = directory / "stage"
        init_vault(stage, ["core"], init_git=init_git)
        for path in files["entities"]:
            content = path.read_text()
            header = "---\ntitle: Sample\nsummary: Example document\nkind: entity\nupdated: 2026-01-01\n---\n"
            (stage / "nodes/core" / path.name).write_text(header + content)
        for path in files.get("sessions", ()):
            target = stage / "captures/processed/imported-sessions"
            target.mkdir(exist_ok=True)
            shutil.copyfile(path, target / path.name)
        _write_horizon(stage)
        write_map(stage)
        if any(issue.severity == "error" for issue in lint_vault(stage)):
            raise ValueError("Invalid fixture vault")
        destination.mkdir(exist_ok=True)
        result = _apply_stage(stage, destination, init_git=init_git, allow_overwrite=allow_overwrite)
        applied = True
    finally:
        try:
            shutil.rmtree(directory)
        except OSError as error:
            if not applied:
                raise
            result["retained_stage"] = str(directory)
            result["cleanup_warning"] = " ".join(filter(None, (result.get("cleanup_warning"), str(error))))
    return {"applied": True, **result}
