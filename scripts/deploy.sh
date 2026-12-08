#!/usr/bin/env bash
# ============================================================
# Deploy one commit to this server, with automatic rollback.
# ============================================================
#   scripts/deploy.sh <40-char commit SHA>
#
# Used by GitHub Actions (deploy.yml) through a restricted SSH key,
# and can be run by hand the same way. Steps:
#   1. refuse if the checkout has local edits to tracked files
#   2. back up both databases + MinIO (scripts/backup.sh)
#   3. fetch and check out the commit (detached)
#   4. rebuild and restart the containers (migrations run when the
#      backend starts), reload nginx
#   5. wait until the backend is healthy and the site answers
#   6. if not: check out the previous commit, rebuild, and exit 1
#
# Rollback does not undo database migrations; the backup from step 2
# is there for that (restore steps: docs/deployment.md, "Backups").
#
# Forced-command use (authorized_keys, one line) — always runs the deploy.sh
# from the latest main, so an old checkout can't leave you without it:
#   command="cd /opt/ans && git fetch -q origin main && git show FETCH_HEAD:scripts/deploy.sh > /tmp/ans-deploy.sh && APP_DIR=/opt/ans bash /tmp/ans-deploy.sh",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA... github-deploy
# The SHA then arrives in $SSH_ORIGINAL_COMMAND.
# ============================================================
set -euo pipefail

APP_DIR="${APP_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
cd "$APP_DIR"

# This script checks out other commits, which rewrites scripts/deploy.sh while
# bash is still reading it. Run from a private copy instead.
if [ -z "${ANS_DEPLOY_COPY:-}" ]; then
  copy="$(mktemp /tmp/ans-deploy.XXXXXX.sh)"
  cp "$0" "$copy"
  ANS_DEPLOY_COPY=1 APP_DIR="$APP_DIR" exec bash "$copy" "$@"
fi

SHA="${1:-${SSH_ORIGINAL_COMMAND:-}}"
SHA="$(printf '%s' "$SHA" | tr -d '[:space:]')"
if ! printf '%s' "$SHA" | grep -Eq '^[0-9a-f]{40}$'; then
  echo "usage: deploy.sh <40-character commit SHA>" >&2
  exit 2
fi

DC=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-240}"   # seconds to wait for a healthy backend

log() { echo "[$(date '+%F %T')] $*"; }

# One deploy at a time (also covers someone deploying by hand)
exec 9>"$APP_DIR/.deploy.lock"
if ! flock -n 9; then
  log "Another deploy is running; waiting for it to finish..."
  flock 9
fi

env_value() {
  grep -E "^$1=" .env 2>/dev/null | tail -n 1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}
DOMAIN="$(env_value DOMAIN)"

# ── 1. Clean checkout? ─────────────────────────────────────
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  log "ABORT: tracked files were edited on the server. Commit them to GitHub or undo them:"
  git status --short --untracked-files=no
  exit 1
fi
PREVIOUS="$(git rev-parse HEAD)"
log "Deploying $SHA (currently on $PREVIOUS)"

# ── 2. Backup ──────────────────────────────────────────────
if [ -z "${BACKUP_ROOT:-}" ]; then
  if mkdir -p /opt/ans-backups 2>/dev/null && [ -w /opt/ans-backups ]; then
    BACKUP_ROOT=/opt/ans-backups
  else
    BACKUP_ROOT="$HOME/ans-backups"
  fi
fi
export BACKUP_ROOT
log "Backing up to $BACKUP_ROOT ..."
bash scripts/backup.sh

# ── 3. Fetch + check out ───────────────────────────────────
git fetch --quiet origin
if ! git cat-file -e "${SHA}^{commit}" 2>/dev/null; then
  log "ABORT: commit $SHA not found on GitHub"
  exit 1
fi
git checkout --quiet --detach "$SHA"

wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT)) status cid
  cid="$("${DC[@]}" ps -q backend)"
  while [ $SECONDS -lt $deadline ]; do
    status="$(docker inspect -f '{{.State.Health.Status}}' "$cid" 2>/dev/null || echo missing)"
    if [ "$status" = "healthy" ]; then
      # And through nginx, the way users reach it
      if [ -z "$DOMAIN" ] || curl -fsS -o /dev/null --max-time 10 --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN/api/v1/health"; then
        return 0
      fi
    fi
    sleep 5
  done
  log "Backend health: ${status:-unknown}"
  return 1
}

start_stack() {
  "${DC[@]}" up -d --build --remove-orphans
  # nginx resolves container addresses at start; reload so it finds the new ones
  "${DC[@]}" exec -T nginx nginx -s reload >/dev/null 2>&1 || "${DC[@]}" restart nginx
}

# ── 4 + 5. Build, start, check ─────────────────────────────
log "Building and starting containers..."
if start_stack && wait_healthy; then
  log "OK: $SHA is live$( [ -n "$DOMAIN" ] && echo " at https://$DOMAIN" )"
  docker image prune -f >/dev/null 2>&1 || true
  exit 0
fi

# ── 6. Roll back ───────────────────────────────────────────
log "FAILED: new version is not healthy. Last backend log lines:"
"${DC[@]}" logs --tail=40 backend || true
log "Rolling back to $PREVIOUS ..."
git checkout --quiet --detach "$PREVIOUS"
if start_stack && wait_healthy; then
  log "Rolled back to $PREVIOUS; the site is up on the previous version."
else
  log "ROLLBACK ALSO UNHEALTHY — check the server by hand: ${DC[*]} ps / logs"
fi
exit 1
