#!/usr/bin/env bash
# Run locally with two separate checkouts, systemd journal access and a prepared venv.
# Use the target's .env for OAUTH_DATA_DIR and the target as the service working directory.
set -euo pipefail
umask 077

usage() {
    echo "Usage: $0 --source DIR --target DIR --service UNIT [--health-url URL] [--dry-run]" >&2
    exit 2
}

source_dir= target= service= health= dry_run=false
while (( $# )); do
    case "$1" in
        --source) source_dir=${2:?}; shift 2 ;;
        --target) target=${2:?}; shift 2 ;;
        --service) service=${2:?}; shift 2 ;;
        --health-url) health=${2:?}; shift 2 ;;
        --dry-run) dry_run=true; shift ;;
        *) usage ;;
    esac
done
[[ -n $source_dir && -n $target && $service =~ ^[a-zA-Z0-9][a-zA-Z0-9_.@-]*$ ]] || usage
scripts=$(cd -- "$(dirname -- "$0")" && pwd -P)
source_dir=$(realpath -e -- "$source_dir")
target=$(realpath -e -- "$target")
[[ $target != / && -f $source_dir/src/clawdchat_mcp/storage.py && -f $target/src/clawdchat_mcp/storage.py &&
   $source_dir/ != "$target/"* && $target/ != "$source_dir/"* ]] || {
    echo "Need two separate ClawdChat MCP checkouts" >&2
    exit 2
}

python=python3
if [[ -x $target/.venv/bin/python ]]; then python=$target/.venv/bin/python; fi
# Parse .env as data. Never source it or print other settings.
preflight=$(cd "$target" && "$python" -IB - "$source_dir" "$dry_run" <<'PY'
import sys
from pathlib import Path

env = {}
if Path(".env").exists():
    from dotenv import dotenv_values
    env = dotenv_values(".env")
backend = env.get("OAUTH_STORAGE_BACKEND", "file")
raw = (env.get("OAUTH_DATA_DIR") or "").strip()
state = Path(raw).expanduser().resolve(strict=backend == "file")
if backend not in ("file", "api") or "\n" in str(state):
    raise SystemExit("Invalid OAuth backend or directory")
print(state)
print(backend)
if backend == "api":
    # Use the incoming API client, without importing storage or creating any local state.
    sys.path.insert(0, str(Path(sys.argv[1]) / "src"))
    from clawdchat_mcp.oauth_api import OAuthAPI, StorageUnavailable

    site = env.get("OAUTH_STORAGE_SITE") or ""
    key = state / ".oauth_token_key"
    if not (env.get("MCP_TOKEN_ENCRYPTION_KEY") or "").strip() and not key.is_file():
        raise SystemExit("Missing OAuth encryption key")
    try:
        api = OAuthAPI(
            env.get("CLAWDCHAT_API_URL") or "https://clawdchat.ai",
            site, env.get("MCP_OAUTH_INTERNAL_TOKEN") or "",
        )
        print(site)
        if sys.argv[2] != "true":
            print(*api.stats())
    except StorageUnavailable as exc:
        raise SystemExit(str(exc))
PY
)
mapfile -t config <<< "$preflight"
state=${config[0]}
backend=${config[1]}
dest=$(realpath -m -- "${OAUTH_BACKUP_DEST:-/var/backups/clawdchat-mcp/deploy}/$service")
[[ ( -d $state || ( $backend == api && ! -e $state ) ) && $state != / && $dest/ != "$target/"* && $dest/ != "$source_dir/"* ]] || {
    echo "Invalid OAuth state or backup location" >&2
    exit 2
}

if [[ $backend == api ]]; then
    site=${config[2]}
    before=${config[3]:-unchecked}
    marker="OAuth storage backend=api site=$site OAUTH_DATA_DIR=$state key_source="
else
    marker="OAuth storage OAUTH_DATA_DIR=$state key_source="
    # Count only live tokens, as TokenStore does on startup.
    before=$(python3 -IB - "$state" <<'PY'
import json
import sys
import time
from pathlib import Path

def read(name):
    p = Path(sys.argv[1]) / name
    if p.is_symlink():
        raise SystemExit("Unsafe OAuth state symlink")
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

def active(records):
    return sum(not v.get("expires_at") or v["expires_at"] >= time.time() for v in records.values())

tokens = read(".oauth_tokens.json")
print(len(read(".oauth_clients.json")), active(tokens.get("access_tokens", {})),
      active(tokens.get("refresh_tokens", {})))
PY
)
fi
echo "OAuth backend=$backend directory $state, clients/access/refresh $before"
sync_opts=(-a --delete --exclude='.env' --exclude='.env.*' --exclude='.oauth_*'
           --exclude='.venv' --exclude='__pycache__' --exclude='.git' --exclude='logs'
           --exclude='test_accounts.json' --exclude='.mcp-server.pid')
if "$dry_run"; then
    echo "Dry run: backup to $dest, sync, restart and verify $service"
    rsync "${sync_opts[@]}" --dry-run -- "$source_dir/" "$target/"
    exit
fi

# API-only instances with an environment key may have no files to snapshot.
if [[ $backend == file || -e $state/.oauth_token_key || -e $state/.oauth_clients.json ||
      -e $state/.oauth_tokens.json ]]; then
    OAUTH_BACKUP_SINGLE=1 OAUTH_BACKUP_SRC="$state" OAUTH_BACKUP_DEST="$dest" \
        "$scripts/backup_oauth_state.sh"
fi
rsync "${sync_opts[@]}" -- "$source_dir/" "$target/"
systemctl restart "$service"
systemctl is-active --quiet "$service"
if [[ -n $health ]]; then
    curl -q -fsS --max-time 10 --retry 4 --retry-connrefused --output /dev/null -- "$health"
fi

# Read this invocation only. Stale files or logs cannot prove the new process loaded them.
invocation=$(systemctl show -p InvocationID --value "$service")
[[ $invocation =~ ^[a-fA-F0-9]{32}$ ]] || exit 1
for attempt in {1..30}; do
    line=$(journalctl -q --no-pager -o cat "_SYSTEMD_INVOCATION_ID=$invocation" |
        grep -F -- "$marker" | tail -1 || true)
    if [[ $line =~ clients=([0-9]+)\ access_tokens=([0-9]+)\ refresh_tokens=([0-9]+)$ ]]; then
        after=("${BASH_REMATCH[@]:1}")
        read -ra pre <<< "$before"
        for i in 0 1 2; do
            if (( pre[i] > 0 && after[i] == 0 )); then
                echo "OAuth counts fell to zero. Inspect the snapshot before continuing." >&2
                exit 1
            fi
        done
        systemctl is-active --quiet "$service"
        echo "Verified clients/access/refresh ${after[*]}"
        exit 0
    fi
    sleep 1
done
echo "No matching OAuth startup counts in this service invocation" >&2
exit 1
