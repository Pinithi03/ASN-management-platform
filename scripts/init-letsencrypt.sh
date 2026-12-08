#!/usr/bin/env bash
# ============================================================
# First Let's Encrypt certificate for the production nginx.
# ============================================================
# Run once on the server, from the repo root, after .env is filled in
# and the domain's DNS A record points at this server:
#
#   bash scripts/init-letsencrypt.sh            # real certificate
#   bash scripts/init-letsencrypt.sh --staging  # test run (untrusted cert, no rate limits)
#   bash scripts/init-letsencrypt.sh --force    # replace an existing certificate
#
# nginx cannot start without a certificate, so this script:
#   1. creates a temporary self-signed certificate,
#   2. starts nginx (and the rest of the stack),
#   3. replaces it with a real one from Let's Encrypt (webroot challenge),
#   4. reloads nginx.
# Renewal afterwards is automatic (certbot service, every 12 hours).
# ============================================================
set -euo pipefail

cd "$(dirname "$0")/.."

DC=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)

# Read one value from .env without sourcing it (some values are not valid shell).
env_value() {
  grep -E "^$1=" .env | tail -n 1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

[ -f .env ] || { echo "No .env in $(pwd). Copy .env.example to .env and fill it in first." >&2; exit 1; }

DOMAIN="$(env_value DOMAIN)"
EMAIL="$(env_value LETSENCRYPT_EMAIL)"
[ -n "$DOMAIN" ] || { echo "Set DOMAIN in .env" >&2; exit 1; }
[ -n "$EMAIL" ] || { echo "Set LETSENCRYPT_EMAIL in .env (expiry warnings go there)" >&2; exit 1; }

STAGING=""
FORCE=""
for arg in "$@"; do
  case "$arg" in
    --staging) STAGING="--staging" ;;
    --force) FORCE=1 ;;
    *) echo "Unknown option: $arg" >&2; exit 1 ;;
  esac
done

LIVE="/etc/letsencrypt/live/$DOMAIN"

if [ -z "$FORCE" ] && "${DC[@]}" run --rm --no-deps --entrypoint sh certbot -c "test -f $LIVE/fullchain.pem && grep -q '$DOMAIN' /etc/letsencrypt/renewal/$DOMAIN.conf" >/dev/null 2>&1; then
  echo "A Let's Encrypt certificate for $DOMAIN already exists. Use --force to replace it."
  exit 0
fi

echo "### 1/4 Temporary self-signed certificate for $DOMAIN"
"${DC[@]}" run --rm --no-deps --entrypoint sh certbot -c "
  mkdir -p $LIVE &&
  openssl req -x509 -nodes -newkey rsa:2048 -days 1 \
    -keyout $LIVE/privkey.pem -out $LIVE/fullchain.pem -subj /CN=localhost"

echo "### 2/4 Starting the stack with nginx"
"${DC[@]}" up -d --build
"${DC[@]}" up -d --force-recreate --no-deps nginx

echo "### 3/4 Requesting the Let's Encrypt certificate"
"${DC[@]}" run --rm --no-deps --entrypoint sh certbot -c "
  rm -rf $LIVE /etc/letsencrypt/archive/$DOMAIN /etc/letsencrypt/renewal/$DOMAIN.conf"
"${DC[@]}" run --rm --no-deps --entrypoint certbot certbot \
  certonly --webroot -w /var/www/certbot \
  -d "$DOMAIN" --email "$EMAIL" \
  --rsa-key-size 4096 --agree-tos --no-eff-email $STAGING

echo "### 4/4 Reloading nginx"
"${DC[@]}" exec nginx nginx -s reload

echo "Done: https://$DOMAIN"
