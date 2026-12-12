# Install Trusty on a private computer or shared server

Use an always-on computer you control, Docker Engine 28+ with Compose v2
(or current Docker Desktop), Git, OpenSSL, and Tailscale on both the host
and your phone. On Windows use Docker Desktop's WSL2 integration and run
the shell commands inside WSL2. Install Tailscale on the host that accepts
the loopback connection. The procedure uses your own disk and a personal
tailnet. It needs no cloud host, AI subscription or domain.

For the shared Ubuntu server complete the [read-only preflight](server-preflight.md)
first. The default project is `trusty` with a dedicated bridge. Each container
has a one-CPU ceiling, 128 PIDs and rotated JSON logs (10 MB × 3). Database,
single-worker app and individual tools have 768, 512 and 768 MiB ceilings.
Override the resource variables in deploy/.env.example only after measuring
headroom. Run one tool at a time; even queued processes consume resources.
During builds allow extra memory and schedule away from other workloads.
PostgreSQL uses 192 MB shared buffers, a 512 MB planner cache estimate,
8 MB work memory per operation, 64 MB maintenance memory and 30 connections.
Memory limits are ceilings, not reservations.

All containers drop all capabilities and disable privilege escalation.
The pinned DB image initializes and restarts as its native postgres user on
a Docker-managed named volume. No root-to-postgres switch or ownership repair
is needed. An existing data directory must already be owned by that user.
Investigate permission failures before changing ownership on a shared host.

## Prepare a private checkout

Run these commands from the repository root on Linux, macOS or WSL2.
Use a clean checkout of the reviewed revision. Keep the project directory
and Compose project name stable so upgrades reuse the same volumes.

```sh
umask 077
cp deploy/.env.example .env
chmod 600 .env
openssl rand -hex 32
git rev-parse HEAD
```

Edit the local `.env`. Paste the generated hex password into
`POSTGRES_PASSWORD` and the full commit into `TRUSTY_CODE_COMMIT`.
Replace `<CONTACT_EMAIL>` with a monitored address and supply your
organization name. Choose an absolute `TRUSTY_BACKUP_DIR` **outside the
repository**. Keep the password with your private recovery records. It
initializes PostgreSQL on first start. Editing it later requires a matching
database password change. Compose builds the container database URL using
the password and service name `db`. Keep the raw mount at
`/var/lib/trusty/raw` because the database records this path.

Create the host backup directory before using Compose. For example on Linux
or WSL2 with standard Docker, replace the example path below with the exact
value in your .env. Give the recovery container (UID 10001) private write
access. With rootless Docker use the corresponding mapped host UID. On
Docker Desktop use a shared host folder accessible by the container.

```sh
sudo install -d -m 0700 -o 10001 -g 10001 /absolute/path/outside/checkout/trusty-backups
docker compose config --quiet
docker compose build app migrate listings ingest backup restore
docker compose up -d db
docker compose run --rm migrate
docker compose run --rm listings
docker compose run --rm ingest --ticker AAPL
docker compose up -d app
docker compose ps
curl --fail http://127.0.0.1:8000/healthz
```

Visit http://127.0.0.1:8000 and search for AAPL. The host port can be changed
with `IBI_API_PORT`; substitute that port in the local and Tailscale commands.
All operator services require the tools profile or an explicit service name.
Ordinary startup runs only the database and app. The app checks the installed
Alembic revision and exits before listening if it differs. Check
`docker compose logs app` if startup fails. Only the explicit listings and
ingest commands contact the SEC. Repeat `--ticker` to ingest more companies.

## Connect privately

Use two named tailnet identities. Trusty's login boundary is Tailscale:
every authorized device and local host user must be trusted. Enable device
approval, review existing approved devices and tag the server `tag:trusty`.
Use a one-time, short-lived enrollment key. Tagged devices often have node
key expiry disabled by default; review that setting and schedule renewal if
enabled. Keep expiry on personal clients. Restrict tag ownership to admins.

Merge this example into the existing tailnet policy after replacing both
example identities. Grants are additive. Remove overlapping broad grants or
ACLs including default allow-all before relying on this restriction. Verify
in policy tests that each user can reach only TCP 443 on this tag, and an
unrelated identity cannot. Keep other workloads' rules intact.

```json
{
  "tagOwners": {"tag:trusty": ["autogroup:admin"]},
  "grants": [{
    "src": ["owner@example.com", "researcher@example.com"],
    "dst": ["tag:trusty"],
    "ip": ["tcp:443"]
  }]
}
```

To revoke access remove the identity from the grant, revoke its approved
devices and sessions, and retest from that identity. Inspect existing Serve
routes before allocating the endpoint. Never map a public reverse proxy
to Trusty's loopback port. Verify UFW and Docker NAT per the preflight.

```sh
tailscale serve --bg 8000
tailscale serve status
tailscale funnel status
```

Open the reported `https://<machine>.<tailnet>.ts.net` URL on the connected
phone. **Do not use `tailscale funnel`.** Keep router forwarding and public
reverse proxies disabled. With the phone off Wi-Fi and Tailscale disconnected,
the site should be unreachable. Reconnect Tailscale and confirm it opens.

`docker compose ps` should show only `127.0.0.1:8000->8000/tcp` for
the app and no host mapping for PostgreSQL. Check listeners with
`ss -ltnp` (Linux), `netstat -an` (macOS), or `netstat -ano` (Windows).
Neither 8000 nor 5432 should listen on a LAN or wildcard address for Trusty.
The app's internal wildcard bind is confined to its Compose network.
Keep the Docker host, its users and containers trusted. PostgreSQL and the
snapshot directory persist in project-scoped named volumes across restarts.

## Back up, then upgrade

```sh
docker compose run --rm backup
```

Record the printed timestamp. Inside that folder are a custom-format
PostgreSQL dump, a compressed tar of the exact snapshot bytes, and
`manifest.json` with both SHA-256 digests, Alembic revision and the code
commit supplied at build. Build all services from the same clean commit so this identifier matches the
running code. The app can serve during backup. All Compose
writers, migrations and recovery tools take the same exclusive lock.
Avoid manual SQL and volume writes during these operations. A partial
backup is never published as a finished set. Legacy rows missing a hash or
references outside this deployment's raw path fail verification.

Keep a second private copy of the whole set on another disk. Checksums detect
corruption; only restore backups you created and protected against tampering.
The dumps are unencrypted. Use encrypted storage and restrict host access.
Run a scheduled backup, for example with this user crontab (adjust paths,
including the Docker CLI path). Check the log and available space regularly.

```cron
15 2 * * * cd /absolute/path/to/checkout && /usr/bin/docker compose run --rm -T backup >> "$HOME/trusty-backup.log" 2>&1
```

For upgrades: run backup and record the set ID, stop the app with
`docker compose stop app`, then `git pull --ff-only` the reviewed revision.
Update `TRUSTY_CODE_COMMIT` in .env from `git rev-parse HEAD`, run
`docker compose build app migrate listings ingest backup restore`, then
`docker compose up -d db`, `docker compose run --rm migrate` and
`docker compose up -d app`. Check health and an ingested company. Keep
the pre-upgrade backup and corresponding checkout available until validated.

## Restore and rehearse monthly

Every month rehearse on the **separate project** below, from the checkout
matching the backup commit. Set `SET` to the timestamp printed by backup.
The separate project has its own PostgreSQL and raw volumes. Start only its
database. The rehearsal uses the host backup directory read-only.

```sh
SET=20261116T020000000000Z  # replace with your set name
docker compose -p trusty-restore-test build restore
docker compose -p trusty-restore-test up -d db
docker compose -p trusty-restore-test run --rm restore "$SET"
docker compose -p trusty-restore-test exec -T db psql -U ibi -d ibi -c 'SELECT count(*) FROM source_documents'
docker compose -p trusty-restore-test down -v
```

Check the reported verified row count, expected company data and manifest
revision. The final command deletes only the rehearsal project's volumes.
Never use `down -v` on your live project.

For actual recovery, stop the app, pause scheduled jobs and disconnect other
clients. Start the target database alone. Use `docker compose run --rm
restore "$SET"` on a fresh target. Replacing an occupied target requires a
separate explicit decision and `docker compose run --rm restore "$SET"
--replace`. Restore verifies both hashes, loads a staging database, verifies
every archived source against its stored SHA-256 and checks the restored
revision. It only adds immutable files, refusing byte conflicts. After those
checks, a single PostgreSQL transaction switches databases. On failure the
original database remains selected; newly copied unreferenced files can remain.
Budget disk space for both databases, staged snapshots and the backup.
The prior database is retained under the name printed at success. Keep it
until recovery is confirmed. Start the app using the matching code revision,
check health and open a company page. Migrate explicitly only when upgrading.

## Retention and private off-site pull

The backup checks free space before starting (default 1,024 MiB). Allow more
than a full set plus normal growth. After publishing and verifying a new set
it retains the newest 14 verified sets by UTC name. Partial sets and unrelated
directories are outside rotation. Damaged sets are preserved and reported. Investigate errors and free-space warnings;
a failed new backup cannot trigger pruning.

By default **pull** one completed set from the owner's computer over Tailscale.
Keep private SSH keys only on the owner device. The Trusty tag admits only
HTTPS. Use a separately authorized private management path, for example an
existing tailnet SSH bastion with access to the server's private management
IP. Grant only the owner access to that bastion. Do not open port 22 on the
Trusty tag or add public ingress. If no such path exists, arrange it before
installation. On the server use a dedicated read-only rsync account restricted
to the backup tree (forced `rrsync -ro`, no forwarding or interactive login);
grant it read/traverse access to new UID-10001 sets via a restricted read-only
export or an operator-prepared private staging copy. Confirm it can read the
selected set. Verify both SSH host keys. The Singapore host holds no key to
the owner's computer.

From a private encrypted disk on the owner computer, select the exact UTC
name printed by a successful backup. Substitute your management aliases.
Run the following as a single shell script; publish the local copy only after
both hashes match. Keep independent retention off-site. Repeat the monthly
restore rehearsal using this disk as TRUSTY_BACKUP_DIR.

```sh
set -eu
umask 077
SET=20261116T020000000000Z
test ! -e "$SET"
stage=$(mktemp -d ./.incoming-XXXXXXXX)
rsync -rt -e 'ssh -J owner@bastion.tailnet.ts.net' \
  "backup-reader@server-private:$SET/" "$stage/"
python3 - "$stage" <<'PYOFF'
import hashlib, json, pathlib, sys
p = pathlib.Path(sys.argv[1])
manifest = json.loads((p / "manifest.json").read_text())
for name in ("database.dump", "snapshots.tar.gz"):
    with (p / name).open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != manifest["sha256"][name]:
            raise SystemExit(f"Hash mismatch: {name}")
PYOFF
mv "$stage" "$SET"
```

After validating a restore, verifying the off-site copy and obtaining operator
confirmation, list prior databases with `docker compose exec db psql -U ibi -d
postgres -c '\l trusty_previous_*'`. Match the full name printed by restore.
Remove just that confirmed name with `docker compose exec db dropdb -U ibi
--interactive trusty_previous_EXACTHEX`. Never use a wildcard for deletion.

## Read-only monitoring

Run `scripts/trusty-healthcheck.sh` from a trusted operator account with Docker
access and read access to backup sets. It reads Compose configuration privately,
checks app and DB health, loopback HTTP, SQL, missing source hashes, the newest
set's hashes and age (default 36 hours), and free space on both the database and backup filesystems.
One FAIL line makes the exit status nonzero. A missing source SHA-256 prevents
backup; investigate the archived evidence before retrying. The monitor never
repairs data. Run off-peak since checking both hashes reads the full set.
For example place this in that account's crontab and review journal output
with `journalctl -t trusty-health`. Docker restart policies handle process
exits; an unhealthy running process still needs operator attention.

```cron
30 3 * * * /absolute/path/to/checkout/scripts/trusty-healthcheck.sh 2>&1 | logger -t trusty-health
```

## Telegram daily report

Create a private bot with BotFather. Each authorized user opens a private chat
with the bot to permit delivery. Obtain their positive numeric user/chat ID
privately from a trusted Telegram client or their own Telegram data export.
The service accepts no commands and never polls for updates. Keep the token
and IDs only in the server's mode-0600 .env. Configure the commented Telegram
settings in deploy/.env.example. Choose one or two distinct private IDs.
`IBI_TELEGRAM_WATCHLIST` is optional and limits display to stored tracked
companies. An empty filter displays all companies in each eligible refresh.
`IBI_TELEGRAM_LOOKBACK_DAYS` is deprecated and ignored.

Telegram reads audited SEC refresh runs and contacts only api.telegram.org.
A sample schedule is refresh at 06:15 and Telegram at 07:30, both
America/Bogota. Use `IBI_TELEGRAM_TIMEZONE=America/Bogota` and
`IBI_TELEGRAM_SEND_AT=07:30`. These are examples only.

Deployment requires separate owner authorization. First verify a backup and
restore drill. Then authorize database migrations through `a19e4f683b21`,
`e36a91d52b74` and `ab6d47c903e1`. Deploy the reviewed build only after
the upgrade succeeds. Preview it with
`docker compose run --rm telegram run-once --dry-run`. The preview reads
history under the maintenance lock and records no receipts.

On spring-forward days delivery moves to the next valid local minute. On a
repeated time it runs at the first occurrence. A late start catches up today's
missing recipients. The latest due day is checked for all configured recipients.
Up to 14 undelivered runs carry forward per report, including incomplete runs
with explicit warnings. A failed send leaves the audit backlog eligible.
Telegram messages already accepted before a partial failure, lost response,
or crash can repeat on retry.

To revoke access, stop the service, remove the recipient from .env and recreate
the service with the profile enabled. To rotate the token, revoke it in BotFather,
replace it privately and recreate the service. A token or recipient change
starts fresh delivery history for that fingerprint, including recent filings.

### Before production

Telegram bounds each run's protected text to 2,000 UTF-16 code units after
escaping. It keeps run IDs, completeness, error categories and exact counts,
with fewer reasons or tickers shown when needed. Running and out-of-order
notices show up to five detailed entries each and count the remaining runs.

If the privacy guard detects configured credentials in a report, Telegram
renders it once more without company names and checks it again. A report that
still contains private configuration or cannot fit safely stays eligible
without recording successful receipts. Delivery remains at least once, so
messages already accepted by Telegram may repeat after a partial failure.

This change enables no timers or production deployment. Before increasing
intensive monitoring beyond 50 companies, PR-3c must pass independent review
and be merged. Any increase to that limit requires a separate change.
