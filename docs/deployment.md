# Deployment Guide

The production setup is one Ubuntu VPS running the whole stack with Docker Compose,
behind a domain with a Let's Encrypt certificate.

| File | Purpose |
| --- | --- |
| `docker-compose.yml` | Base: every service, no public ports except nginx |
| `docker-compose.prod.yml` | Production: HTTPS, certbot, loopback-only admin tools, log rotation |
| `docker-compose.override.yml` | Development only. **Never used on the server** |
| `docker/nginx/templates/default.conf.template` | Production nginx (HTTPS, `${DOMAIN}`) |
| `scripts/init-letsencrypt.sh` | First certificate |
| `scripts/backup.sh` | Nightly backup of both databases and MinIO |
| `backend/app/scripts/seed_production.py` | The one company row the app needs |

Docker Compose loads `docker-compose.override.yml` automatically when no `-f` is
given, so on the server **always name both files**. Put this alias in `~/.bashrc`:

```bash
alias dc='docker compose -f docker-compose.yml -f docker-compose.prod.yml'
```

The commands below use `dc` and run from the repo folder (`/opt/ans`).

## Development (local)

```bash
make docker-up        # base + docker-compose.override.yml
```

See `docs/development.md`.

## What runs where

| Service | Reachable from | How |
| --- | --- | --- |
| Portal, API, Keycloak login | Internet | `https://<DOMAIN>` (nginx, port 443; port 80 only redirects) |
| Keycloak admin console | Server only | SSH tunnel to `127.0.0.1:8080` |
| Flower (Celery monitor) | Server only | SSH tunnel to `127.0.0.1:5555`, basic auth |
| MinIO console | Server only | SSH tunnel to `127.0.0.1:9001` |
| Postgres, Redis, RabbitMQ, MinIO API | Docker network only | — |

nginx also blocks `/auth/admin/` and `/auth/realms/master/` from the internet.
The backend talks to Keycloak directly on the Docker network, so it is not affected.

## 1. Server preparation (once)

Ubuntu 22.04 or 24.04, at least 4 vCPU, 8 GB RAM and 80 GB SSD
(email attachments grow over time; watch the disk).

```bash
# Docker Engine + Compose plugin (official repository)
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"        # log out and in again

# Firewall: SSH, HTTP, HTTPS only
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
```

Docker publishes ports past ufw, which is why the admin tools are bound to
`127.0.0.1` in `docker-compose.prod.yml` rather than relying on the firewall.

DNS: create an **A record** for the domain pointing at the server's public IP, and
wait until `dig +short <DOMAIN>` returns it. Let's Encrypt needs this.

## 2. Code and `.env` (once)

```bash
sudo mkdir -p /opt/ans && sudo chown "$USER" /opt/ans
git clone <repo-url> /opt/ans
cd /opt/ans
git checkout main                     # or the release branch
cp .env.example .env
chmod 600 .env
```

Fill in `.env`. Generate every secret with `openssl rand -hex 32` (or `-base64 32`).

| Variable | Production value |
| --- | --- |
| `DOMAIN` | `portal.example.com` (no `https://`) |
| `LETSENCRYPT_EMAIL` | IT mailbox for certificate warnings |
| `PORTAL_URL` | `https://<DOMAIN>` (supplier login link, Keycloak redirects) |
| `KEYCLOAK_PUBLIC_URL` | `https://<DOMAIN>/auth` (also baked into the frontend build) |
| `KEYCLOAK_INTERNAL_URL` | `http://keycloak:8080/auth` |
| `CORS_ORIGINS` | `["https://<DOMAIN>"]` |
| `SECRET_KEY` | random; **keep it** (it signs supplier Excel templates) |
| `POSTGRES_PASSWORD`, `KEYCLOAK_DB_PASSWORD`, `RABBITMQ_PASSWORD`, `MINIO_ROOT_PASSWORD` | random |
| `KC_BOOTSTRAP_ADMIN_USERNAME` / `_PASSWORD` | temporary Keycloak admin, deleted in step 5 |
| `KEYCLOAK_CLIENT_SECRET` | random |
| `FLOWER_USER`, `FLOWER_PASSWORD` | Flower basic auth |
| `IMAP_*` | the mailbox the PO emails arrive in (Hostinger: `imap.hostinger.com`, 993, SSL) |
| `SMTP_*` | outgoing mail (Hostinger: `smtp.hostinger.com`, **587**, `SMTP_USE_TLS=true`) |
| `KEYCLOAK_SMTP_*` | same mailbox, for Keycloak's password emails |
| `DEFAULT_COMPANY_ID` | `00000000-0000-0000-0000-000000000001` |

`ENVIRONMENT=production` and `DEBUG=false` are forced by `docker-compose.prod.yml`
(this also turns off `/docs` and the email test endpoints).

Check the result; it must print the merged config without errors:

```bash
dc config > /dev/null && echo OK
```

## 3. First start and certificate (once)

```bash
bash scripts/init-letsencrypt.sh --staging   # optional dry run against Let's Encrypt staging
bash scripts/init-letsencrypt.sh --force     # real certificate (use --force after a staging run)
```

The script builds and starts the whole stack with a temporary certificate, then
replaces it with the real one and reloads nginx. Renewal afterwards is automatic:
the `certbot` service runs `certbot renew` every 12 hours and nginx reloads every 6 hours.

Database migrations run automatically when the backend starts. Check them:

```bash
dc ps                       # everything "running" / "healthy"
dc logs backend | grep -i -E "migration|alembic|error"
```

The backend runs 4 workers and each checks migrations at start. If the first
start logs a migration error, run `dc restart backend` once and check again.

## 4. Seed data (once, after the first start)

```bash
dc exec backend python -m app.scripts.seed_production
```

Creates only the primary company (`…0001`, SIRIO), which email ingest, shipments and
the Sync button rely on. No demo suppliers or users. Plants are defined in the
frontend code, not in the database. Running it again changes nothing.

Do **not** run `make db-seed` or `scripts/seed_keycloak_dev.py` on the server: they
create demo data and test users.

## 5. Keycloak (once)

The realm (`docker/keycloak/realm-oniverse.json`) is imported automatically on the
**first** start only, with `PORTAL_URL`, the client secret and `KEYCLOAK_SMTP_*` from
`.env`. Later edits to `.env` or to the realm file do not change an existing realm;
change those in the admin console.

Open the admin console through an SSH tunnel from your own machine:

```bash
ssh -L 8080:127.0.0.1:8080 <user>@<server>
# then browse to http://localhost:8080/auth/admin/
```

1. Log in with the bootstrap admin. In the **master** realm create named admins with
   OTP, log in as one of them, then delete the bootstrap account.
2. Realm **oniverse** → Realm settings → General → **Require SSL: External requests**
   (already set for a fresh import; check it on a realm imported earlier).
3. Clients → **ans-frontend**: Root URL `https://<DOMAIN>`, Valid redirect URIs
   `https://<DOMAIN>/*`, Web origins `+`.
4. Realm settings → **Email**: check the sender and send a test email.
5. Users → create the portal admins and give them the realm role **ADMIN**.
   Suppliers are created from the portal (Suppliers → New supplier).

## 6. Check the deployment

- [ ] `https://<DOMAIN>` loads with a valid certificate; `http://` redirects to it
- [ ] Admin login works; a supplier onboarded from the portal can log in
- [ ] `https://<DOMAIN>/auth/admin/` answers 403 (admin console only through the tunnel)
- [ ] Email inbox → Sync fetches new PO emails
- [ ] The supplier welcome email arrives with the `https://<DOMAIN>` link
- [ ] `bash scripts/backup.sh` writes a folder in `/opt/ans-backups/`

## Updating

**Normally: automatic.** Merge a PR into `main`. GitHub Actions (`.github/workflows/ci.yml`)
runs the backend tests (including the end-to-end test), the frontend build and tests, and the
production Docker builds. If all pass, `deploy.yml` logs in to the server and runs
`scripts/deploy.sh <commit>`, which:

1. backs up the server
2. checks out that commit
3. rebuilds the containers and checks that the site is healthy
4. rolls back to the previous commit if it isn't

To redeploy by hand, go to **Actions → Deploy → Run workflow**. Leave the SHA empty to deploy the latest `main`.

Release flow: feature branch → PR to `development` (CI runs) → test on the Mac → PR
`development` → `main` → merge = deploy.

### One-time CI/CD setup

1. On the Mac, create a key used only by GitHub, then print the private key, the public key, and the server's host key:
   ```bash
   ssh-keygen -t ed25519 -N "" -C github-deploy -f ~/.ssh/ans_github_deploy
   cat ~/.ssh/ans_github_deploy        # → secret VPS_SSH_KEY (whole file)
   cat ~/.ssh/ans_github_deploy.pub    # → step 2
   ssh-keyscan -t ed25519 <server-ip>  # → secret VPS_KNOWN_HOSTS
   ```
2. On the server, as `deploy`, add **one line** to `~/.ssh/authorized_keys`. The key can then only run
   the deploy script: no shell, no tunnels.
   ```
   command="cd /opt/ans && git fetch -q origin main && git show FETCH_HEAD:scripts/deploy.sh > /tmp/ans-deploy.sh && APP_DIR=/opt/ans bash /tmp/ans-deploy.sh",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty <contents of ans_github_deploy.pub>
   ```
3. In GitHub, go to **Settings → Environments → New environment `production`** and add the secrets
   `VPS_HOST` (server IP), `VPS_SSH_KEY` and `VPS_KNOWN_HOSTS`. Optional: under **Required reviewers**, add
   yourself so every deploy waits for a click.
4. Delete the private key from the Mac once it is in GitHub (`rm ~/.ssh/ans_github_deploy`).

### By hand (same thing the pipeline does)

```bash
cd /opt/ans
bash scripts/deploy.sh "$(git ls-remote origin refs/heads/main | cut -f1)"
```

Or the old way, without backup or rollback:

```bash
cd /opt/ans
git pull
dc up -d --build
dc logs -f --tail=100 backend
```

Migrations run on start. After changing `.env`, run `dc up -d` (a plain `restart`
keeps the old values). After changing `KEYCLOAK_PUBLIC_URL` or the realm name, rebuild
the frontend: `dc up -d --build frontend`.

## Admin tools (SSH tunnel)

```bash
ssh -L 8080:127.0.0.1:8080 -L 5555:127.0.0.1:5555 -L 9001:127.0.0.1:9001 <user>@<server>
```

| Tool | URL on your machine |
| --- | --- |
| Keycloak admin console | http://localhost:8080/auth/admin/ |
| Flower | http://localhost:5555 (`FLOWER_USER` / `FLOWER_PASSWORD`) |
| MinIO console | http://localhost:9001 (`MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD`) |

## Backups

`scripts/backup.sh` writes `/opt/ans-backups/<date>_<time>/` with:

- `ans_platform.dump`: the app database (`pg_dump -Fc`)
- `keycloak.dump`: Keycloak (users, password hashes, realm settings)
- `minio-data.tar.gz`: MinIO data (email attachments, generated files)

and deletes folders older than 14 days (`KEEP_DAYS` to change). Schedule it nightly:

```bash
sudo mkdir -p /opt/ans-backups && sudo chown "$USER" /opt/ans-backups
crontab -e
# 30 2 * * * /opt/ans/scripts/backup.sh >> /opt/ans-backups/backup.log 2>&1
```

Copy the backups off the server as well (for example `rsync` to another host or an
object-storage bucket); a backup on the same disk does not survive losing the server.

### Restore

Stop the services that write, restore, then start everything again:

```bash
B=/opt/ans-backups/<folder>
dc stop backend celery-worker celery-beat keycloak

dc exec -T postgres pg_restore -U ans_user -d ans_platform --clean --if-exists < "$B/ans_platform.dump"
dc exec -T postgres pg_restore -U ans_user -d keycloak --clean --if-exists < "$B/keycloak.dump"

dc stop minio
docker run --rm -i --volumes-from ans-minio alpine:3.20 \
  sh -c 'rm -rf /data/* /data/.[!.]* && tar xzf - -C /data' < "$B/minio-data.tar.gz"

dc up -d
```

Test a restore on a spare machine now and then; an untested backup may not work.

## Logs and certificates

- Every container's log is rotated (10 MB × 3 files): `dc logs -f <service>`.
- Certificate status: `dc run --rm --entrypoint certbot certbot certificates`.
- Force a renewal: `dc run --rm --entrypoint certbot certbot renew --force-renewal && dc exec nginx nginx -s reload`.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `dc` fails with "Set … in .env" | that variable is missing from `.env` |
| nginx restarts in a loop | certificate missing: run `scripts/init-letsencrypt.sh` |
| Login redirects to `localhost` | `KEYCLOAK_PUBLIC_URL` wrong when the frontend was built; fix and `dc up -d --build frontend` |
| "Invalid redirect uri" at login | Keycloak client `ans-frontend` redirect URIs (step 5) |
| Supplier Excel upload says the template is invalid | `SECRET_KEY` changed; the supplier downloads the template again |
| No new emails | `dc logs celery-worker`, IMAP settings, Flower |
