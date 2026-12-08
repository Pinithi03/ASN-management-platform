#!/usr/bin/env bash
# ============================================================
# Nightly backup: both databases + MinIO files, kept 14 days.
# ============================================================
# Writes /opt/ans-backups/<YYYY-MM-DD_HHMM>/
#   ans_platform.dump   pg_dump -Fc of the app database
#   keycloak.dump       pg_dump -Fc of Keycloak (users, passwords, realm)
#   minio-data.tar.gz   MinIO /data (email attachments, generated files)
# and deletes backup folders older than 14 days.
#
# Run from anywhere; cron example (02:30 every night):
#   30 2 * * * /opt/ans/scripts/backup.sh >> /var/log/ans-backup.log 2>&1
#
# Settings (environment): BACKUP_ROOT (default /opt/ans-backups), KEEP_DAYS (default 14)
# Restore steps: docs/deployment.md, "Backups".
# Copy the folder off the server as well; a backup on the same disk
# does not survive losing the server.
# ============================================================
set -euo pipefail

cd "$(dirname "$0")/.."

BACKUP_ROOT="${BACKUP_ROOT:-/opt/ans-backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"
DC=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)

env_value() {
  grep -E "^$1=" .env 2>/dev/null | tail -n 1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

PG_USER="$(env_value POSTGRES_USER)"; PG_USER="${PG_USER:-ans_user}"
PG_DB="$(env_value POSTGRES_DB)"; PG_DB="${PG_DB:-ans_platform}"

umask 077   # dumps contain password hashes and supplier data
DEST="$BACKUP_ROOT/$(date +%F_%H%M)"
mkdir -p "$DEST"
echo "$(date -Is) backup to $DEST"

"${DC[@]}" exec -T postgres pg_dump -U "$PG_USER" -Fc "$PG_DB" > "$DEST/ans_platform.dump"
"${DC[@]}" exec -T postgres pg_dump -U "$PG_USER" -Fc keycloak > "$DEST/keycloak.dump"

# Archive MinIO's data directory through a throwaway container that mounts its volume.
docker run --rm --volumes-from ans-minio alpine:3.20 tar czf - -C /data . > "$DEST/minio-data.tar.gz"

echo "$(date -Is) done: $(du -sh "$DEST" | cut -f1)"

# Retention: remove backup folders older than KEEP_DAYS days.
find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -mtime +"$KEEP_DAYS" -print -exec rm -rf {} +
