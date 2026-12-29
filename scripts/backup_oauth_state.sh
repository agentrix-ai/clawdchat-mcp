#!/usr/bin/env bash
# Daily backup of the state directory and its immediate instance directories.
# Override OAUTH_BACKUP_SRC, OAUTH_BACKUP_DEST and OAUTH_BACKUP_RETENTION_DAYS as needed.
set -euo pipefail
umask 077
python3 -IB - <<'PY'
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

src = Path(os.environ.get("OAUTH_BACKUP_SRC") or "/var/lib/clawdchat-mcp").resolve(strict=True)
dest = Path(os.environ.get("OAUTH_BACKUP_DEST") or "/var/backups/clawdchat-mcp").resolve()
days = int(os.environ.get("OAUTH_BACKUP_RETENTION_DAYS") or "7")
if days < 1 or not src.is_dir() or src == dest or src in dest.parents or dest in src.parents:
    raise SystemExit("Use separate source and backup directories and positive retention")

names = (".oauth_clients.json", ".oauth_tokens.json", ".oauth_token_key")
roots = [src]
if os.environ.get("OAUTH_BACKUP_SINGLE") != "1":
    roots.extend(p for p in src.iterdir() if not p.is_symlink() and p.is_dir())
files = [root / name for root in roots for name in names if (root / name).exists()]
if not files or any(p.is_symlink() or not p.is_file() for p in files):
    raise SystemExit("Missing or unsafe OAuth state. No backups pruned.")

dest.mkdir(mode=0o700, parents=True, exist_ok=True)
stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
snapshot = dest / ("oauth-" + stamp)
with tempfile.TemporaryDirectory(dir=dest) as tmp:
    for path in files:
        output = Path(tmp) / path.relative_to(src)
        output.parent.mkdir(mode=0o700, exist_ok=True)
        shutil.copyfile(path, output)
        output.chmod(0o600)
    Path(tmp).rename(snapshot)
print(snapshot)

# Only prune our completed snapshots, never a partial backup or unrelated directory.
cutoff = time.time() - days * 86400
for old in dest.iterdir():
    if not re.fullmatch(r"oauth-\d{8}T\d{12}Z", old.name) or old.is_symlink():
        continue
    if old.is_dir() and old.stat().st_mtime < cutoff:
        shutil.rmtree(old)
PY
