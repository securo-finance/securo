# Install Securo Lite

Use 64-bit Raspberry Pi OS Lite, Docker Engine and the Docker Compose plugin. Run `uname -m` on the Pi and expect `aarch64`. The default Docker publication binds to loopback. For access from another machine, use a private SSH tunnel, or put a trusted HTTPS endpoint on the LAN and set `FRONTEND_URL` to that browser origin. Use a DNS name and trusted certificate for passkeys over LAN HTTPS. Keep router port forwarding and public ingress disabled.

When installing Docker from the distribution packages on Raspberry Pi OS Trixie (Debian 13), include the separate client package.

```sh
sudo apt update
sudo apt install --no-install-recommends docker.io docker-cli docker-compose
docker compose version
```

If the daemon is running but `docker` is unavailable, install `docker-cli`. The `docker.io` package recommends the client, so `--no-install-recommends` skips it unless you name it explicitly. [Debian Docker daemon package](https://packages.debian.org/trixie/docker.io), [client file list](https://packages.debian.org/trixie/arm64/docker-cli/filelist).

## Prepare images away from the Pi

The profile needs a backend built from this checkout and a precompiled frontend from the same revision. The example uses local image tags. On a build machine with an ARM64 builder or ARM64 emulation and Docker Buildx:

```sh
docker buildx build --platform linux/arm64 -t securo-lite-backend:local -o type=docker,dest=securo-lite-backend.tar backend
docker buildx build --platform linux/arm64 -t securo-lite-frontend:local -o type=docker,dest=securo-lite-frontend.tar frontend
```

Transfer the two image archives and this checkout to the Pi. Run `docker load -i securo-lite-backend.tar` and `docker load -i securo-lite-frontend.tar`. With a private registry, use the matching pinned image references in `.env.lite`. The profile pulls PostgreSQL 16 with pgvector and Redis 8 Alpine. Pin their tested digests for repeatable deployment. Build archives and images are deployment artifacts.

## Configure and start

From the project root on the Pi:

```sh
umask 077
cp .env.lite.example .env.lite
chmod 600 .env.lite
```

Generate two unrelated values with `openssl rand -hex 32` and add them privately to `.env.lite` as `POSTGRES_PASSWORD` and `SECRET_KEY`. Store the key alongside off-host recovery materials in protected storage. Keep the same database password on an existing PostgreSQL volume until you explicitly rotate the PostgreSQL role's password. If migrating an existing install that uses an external Securo key, bring the existing key with the data.

```sh
docker compose --env-file .env.lite -f docker-compose.lite.yml pull db redis
docker compose --env-file .env.lite -f docker-compose.lite.yml up -d --wait
docker compose --env-file .env.lite -f docker-compose.lite.yml --profile on-demand create celery-worker
python3 scripts/lite/validate.py --runtime --require-arm64
```

Open `http://localhost:3000` on the Pi, or forward the port from a LAN client with `ssh -N -L 3000:127.0.0.1:3000 USER@PI` and open that URL on the client. For a LAN TLS proxy, keep the backend on Compose networking, keep the frontend bound to loopback when the proxy runs on the same host, and set `TRUSTED_PROXY_HOPS` and `TRUSTED_PROXY_NETWORKS` to the actual hop count and exact peer addresses, including the Nginx container address. The outer proxy must replace incoming client address headers, forward the browser Host, and allow the initial import and sync to finish. Use a separate trusted proxy address and verify that two clients get distinct login rate-limit buckets. [Securo proxy trust](../adr/0024-client-ip-behind-trusted-proxies.md).

Complete first-run admin setup. Use the upstream user and workspace tools for additional users. Registration is closed by default in this profile. If the instance needs self-registration, enable it for onboarding and recreate the API container to apply the change.

Set Pluggy credentials through Admin Settings, or set `PLUGGY_CLIENT_ID` and `PLUGGY_CLIENT_SECRET` in `.env.lite`. Select the **MeuPluggy** connector in the Accounts connection flow and authorize each linked bank. Click **Sync** on the connection to fetch the data already available in the mirror. Set asset sync on connections that should include investments. The Pi needs outbound access to Pluggy. Market-linked investments may also need Yahoo Finance, and the browser must be able to reach Pluggy Connect. See the [Meu Pluggy integration guide](https://v2.docs.pluggy.ai/en/docs/guides/meu-pluggy-personal-use).

## Maintenance is manual

Lite runs no periodic maintenance on a clock (`MAINTENANCE_AUTOMATIC_ENABLED=false`, ADR 0097). Recurring generation and detection, asset prices and growth rules, invoice schedules and notification evaluation run from their pages' buttons when opened; an operator can dispatch any one job by hand with `docker compose --env-file .env.lite -f docker-compose.lite.yml exec backend python -m app.lite_maintenance <job>` (`recurring`, `detection`, `invoices`, `growth`, `prices`, `notifications`, `rule-packs`, `backups`, or `fx` under scheduled FX). Rule packs refresh at API startup, as before.

The one retained schedule is the twice-daily backup check (03:15 and 15:15 — eligibility is `last_run + period`, so a single daily check landing just before the due instant would skip a whole day). Install the provided units from the checkout — they expect the deployment at `/opt/securo-lite`, including its `.env.lite`; for a different directory, update `WorkingDirectory` in both service units (`securo-lite-maintenance@.service` and `securo-lite-worker.service`) before installing them. These units call the host Docker service and expect the default Lite Compose project name.

```sh
sudo install -m 644 scripts/lite/systemd/* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now securo-lite-backups.timer securo-lite-worker.timer
systemctl list-timers 'securo-lite-*'
sudo systemctl start securo-lite-maintenance@backups.service
sudo journalctl -u securo-lite-maintenance@backups.service -n 20
```

Do not enable the hourly, daily or FX timers in the default profile: the maintenance unit passes `--automatic`, and while automatic maintenance is off that dispatch publishes nothing. They remain for an operator who sets `MAINTENANCE_AUTOMATIC_ENABLED=true` and recreates the API. (The manual `lite_maintenance fx` command takes no `--automatic` flag and still publishes under scheduled FX.) Changing `FX_SYNC_MODE` in `.env.lite` also requires recreating the **worker** container — its environment was fixed when it was created, and recreating only the API leaves the worker skipping every FX task: stop `securo-lite-worker.timer`/`securo-lite-worker.service`, then `docker compose --env-file .env.lite -f docker-compose.lite.yml --profile on-demand up -d --force-recreate celery-worker`, and start `securo-lite-worker.timer` again afterwards — leaving it stopped keeps the recreated worker resident when idle and unreachable by the poller. The backups timer uses host local time and performs one catch-up dispatch after an outage; broker or startup failures are retried up to the unit's start limit, and each workspace's own backup schedule decides what is due. Review worker logs for task completion.

### The worker is on demand, never resident

The Lite profile carries the worker stopped under its `on-demand` profile; the poller above wakes it while the broker holds queued event work (recurring detection after a sync or import, document extraction) and stops it warm once the queue drains. Manual maintenance from the pages runs inline in the API and needs no worker. Use the same directory, project name, and environment file for every command. If converting an existing always-on Lite deployment, let its worker finish before recreating it stopped.

```bash
c=(docker compose --env-file .env.lite -f docker-compose.lite.yml)
"${c[@]}" up -d --wait
"${c[@]}" --profile on-demand create celery-worker
python3 scripts/lite/validate.py --runtime --require-arm64
```

The provided worker unit expects the default Compose project name `securo-lite` on this host. For another project, pass its name as the argument to `worker-on-demand.sh` in the unit. The timer checks the broker every 30 seconds while the API continues to serve requests. Queued tasks also need time for worker startup; manual page actions do not wait for it. When the broker is empty, the worker finishes its current job before stopping. A worker recovering an unacknowledged delivery can stay active until the broker's visibility timeout. [Celery warm shutdown](https://docs.celeryq.dev/en/stable/userguide/workers.html#warm-shutdown), [Redis visibility timeout](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html#visibility-timeout).

## Backup, restore and upgrades

The built-in workspace backup remains available in the UI. Its archive is separate from a full instance recovery. For a full-instance backup, stop the timers and writers, take a PostgreSQL custom-format dump, archive the named attachment volume, and copy both to private off-host storage with the deployment configuration and its stable key. Include the managed backup volume separately if you need its existing ZIP history. Redis's AOF aids restart recovery. Restore into a fresh Redis volume during a full instance recovery.

The commands below use Bash and assume the example project name. Stop `securo-lite-worker.timer`, `securo-lite-worker.service` and the backups timer before stopping the writers, and start the timers after the stack is healthy. Add `--profile on-demand` to the explicit worker stop command, leaving the profile inactive for `up`. After an upgrade or restore, run the worker creation command again before enabling its timer. Choose a protected directory outside the checkout. Run during an agreed maintenance window.

```sh
c=(docker compose --env-file .env.lite -f docker-compose.lite.yml)
umask 077
backup_dir="$(mktemp -d "$HOME/securo-backup.XXXXXX")"
sudo systemctl stop securo-lite-backups.timer securo-lite-worker.timer securo-lite-worker.service
"${c[@]}" stop frontend backend celery-worker
"${c[@]}" exec -T db pg_dump -U postgres -d securo -Fc > "$backup_dir/securo.dump"
"${c[@]}" run --rm --no-deps -T --entrypoint tar backend -C /app/data/attachments -czf - . > "$backup_dir/attachments.tar.gz"
"${c[@]}" up -d --wait
sudo systemctl start securo-lite-backups.timer securo-lite-worker.timer
```

Check both commands succeeded before keeping the backup. Protect the archives and key in transit and at rest. The database dump includes financial data and encrypted provider settings.

Rehearse restore in a **fresh** project with its own volumes. Use a separate private env file with the source key, a loopback port, and a free subnet, its dynamic range and a proxy address outside that range. Set the same Securo image version as the source backup for the first boot. Stop and investigate any restore error before serving that database.

```sh
restore=(docker compose -p securo-lite-restore --env-file /path/to/private/restore.env -f docker-compose.lite.yml)
"${restore[@]}" up -d --wait db redis
"${restore[@]}" exec -T db pg_restore -U postgres -d securo --exit-on-error --single-transaction < "$backup_dir/securo.dump"
"${restore[@]}" run --rm --no-deps -T --entrypoint tar backend -C /app/data/attachments -xzf - < "$backup_dir/attachments.tar.gz"
"${restore[@]}" up -d --wait
```

Verify logins, workspace memberships, finance totals, attachment contents and provider connectivity privately. Before an upgrade, take and verify a fresh backup. Stop the writers, select the new matching images, and run `docker compose --env-file .env.lite -f docker-compose.lite.yml up -d --wait`. The one-shot migration uses the new backend image and the API and worker check the Alembic head. For the Pi acceptance tests, use the [benchmark procedure](benchmarks.md).
