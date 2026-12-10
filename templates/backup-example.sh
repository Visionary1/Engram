#!/bin/sh
set -eu
# Use absolute paths. The memory root contains three committed Git repositories:
# personal, work and .engram (a trusted checkout of the engine).
: "${ENGRAM_MEMORY_ROOT:?Set the absolute memory root}"
: "${ENGRAM_BACKUP_ROOT:?Set a separate directory for backups}"
export ENGRAM_MEMORY_ROOT ENGRAM_BACKUP_ROOT
cd "$ENGRAM_MEMORY_ROOT/.engram"
python3 -m engram.backup --verify-restore
python3 -m engram.backup --verify-only
