# Team VM

One server that several analysts use from their browsers, each with their own account, role, and source access. Two ways to run it; pick one.

| | Docker Compose (recommended) | systemd service |
|---|---|---|
| Runs as | A container, user `app` (uid 10001) | A system user `remnant` |
| Updates | `git pull` and rebuild the image | `git pull`, rebuild the UI, sync Python packages, restart |
| Data | Docker volume `app-data` | `/var/lib/remnant` |
| Best for | Most installs | Hosts where Docker is not allowed |

## Before you start

| Need | Notes |
|---|---|
| VM | Ubuntu 24.04 or Debian 12/13, 2 vCPU, 4 GB RAM to start. A Proxmox LXC works (unprivileged, `nesting` and `keyctl` on) |
| Disk | 20 GB plus room for the logs you keep. Retention is per source (30 days by default) |
| A fixed address | Static IP or a DHCP reservation, and a DNS name analysts will type |
| Firewall | Analysts to TCP 8080 only (or only the reverse proxy nodes, when there is one); SSH for administrators. Examples below |
| A reverse proxy in front? | Read [tls.md, Behind a reverse proxy](tls.md#behind-a-reverse-proxy) first, and set the public URL **before the first start** so the setup link goes through the proxy |
| Logs on the VM | A collector writing files under one folder (see [../ingest/](../ingest/)), or a Grafana Loki to read from ([../ingest/loki.md](../ingest/loki.md)) |

Anything reachable from the network requires sign-in and HTTPS; there is no switch to turn that off. Until the first administrator exists, the server only serves the setup page.

## A. Docker Compose

```bash
curl -fsSL https://get.docker.com | sh            # then log out and back in
git clone https://github.com/Err0ric/remnant /opt/remnant && cd /opt/remnant
cp .env.example .env
```

No internet access on the VM, or a proxy that breaks the build? Use [offline.md](offline.md) instead of the clone and build here.

Edit `.env`:

```
APP_BIND=0.0.0.0
APP_PUBLIC_NAME=siem.example.internal
LOGS_DIR=/var/log/remote
LOGS_GID=4
# RULES_DIR=/opt/sigma/rules
```

| Setting | Meaning |
|---|---|
| `APP_BIND` | Address to publish on; `0.0.0.0` for all interfaces |
| `APP_PUBLIC_NAME` | The name analysts type. Used in the setup link, alert links, and the certificate |
| `LOGS_DIR` | Host folder with log files, mounted read-only at `/logs` |
| `LOGS_GID` | Group that can read those files (4 is `adm` on Debian and Ubuntu, which rsyslog uses) |
| `RULES_DIR` | Optional Sigma rule folder, mounted read-only at `/rules` |

```bash
docker compose up --build -d
docker compose logs app | grep -A1 "one-time link"
docker compose logs app | grep "SHA-256"
```

Open the link from your PC, compare the certificate fingerprint in the browser warning with the log line, and create the administrator. To use your own certificate instead of the generated one, see [tls.md](tls.md).

Updating:

```bash
cd /opt/remnant && git pull && GIT_COMMIT=$(git rev-parse HEAD) docker compose up -d --build --force-recreate app
```

Database changes are applied automatically at start and only ever add to what is there.

Rolling back: Compose builds the image from the checkout, so going back is checking out the version before the update and rebuilding.

```bash
cd /opt/remnant
git reflog -n 5        # where the checkout has been: the entry just below "pull: Fast-forward" is the version before the update
git checkout --detach <commit>
GIT_COMMIT=$(git rev-parse HEAD) docker compose up -d --build --force-recreate app
docker compose logs app | tail -n 20      # look for "listening on"
```

The volume with your data is not touched; see [What rolling back does to your data](#what-rolling-back-does-to-your-data). To roll forward: `git checkout main`, then the update command above.

Lost the administrator password: `docker compose exec app app-admin reset-password <username>`.

## B. systemd service

Needs Python 3.12 (uv installs it; `backend/.python-version` pins it even when the system Python is newer) to run, and Node 22 to build the web UI once per update. Run the commands as root, or prefix each with `sudo`. Tested unchanged, hardening included, in an unprivileged Proxmox LXC on Debian 13: it survived a reboot and used about 105 MB at idle.

```bash
# 1. Tools (as root)
apt-get install -y git curl ca-certificates
curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt-get install -y nodejs

# 2. User and folders
useradd --system --home /var/lib/remnant --shell /usr/sbin/nologin remnant
install -d -o remnant -g remnant -m 0750 /var/lib/remnant
install -d -m 0755 /etc/remnant
install -d -m 0755 /var/log/remote   # or the folder your collector already writes to

# 3. Code, UI, and Python packages (umask 022: the service user must read every file)
umask 022
git clone https://github.com/Err0ric/remnant /opt/remnant
cd /opt/remnant/frontend && corepack enable \
  && COREPACK_ENABLE_DOWNLOAD_PROMPT=0 pnpm install --frozen-lockfile && pnpm build
cd /opt/remnant/backend && UV_PYTHON_INSTALL_DIR=/opt/remnant/.python uv sync --frozen --no-dev
```

`/etc/remnant/remnant.env` (owned by root, mode 0640, group `remnant`):

```
APP__SERVER__HOST=0.0.0.0
APP__SERVER__PORT=8080
APP__SERVER__PUBLIC_NAMES=siem.example.internal
# Behind a reverse proxy: the address people open (no :8080), set before the first start.
# APP__SERVER__PUBLIC_URL=https://siem.example.internal
# Behind a reverse proxy: its node addresses, so the audit log and the login lockout see
# each person's address (docs/install/tls.md, Trusted proxies).
# APP__SERVER__TRUSTED_PROXIES=192.0.2.10,192.0.2.11
APP__SERVER__STATIC_DIR=/opt/remnant/frontend/dist
APP__PATHS__DATA_DIR=/var/lib/remnant
APP__PATHS__ALLOWED_ROOTS=/var/log/remote
APP__PATHS__STARTER_TEMPLATES=/opt/remnant/templates/starter
# APP__PATHS__RULE_ROOTS=/opt/sigma/rules
# Memory budget that query memory is sized from. Auto: 75% of the smallest of
# /proc/meminfo, the cgroup limit, and physical RAM. Set it only if the startup line
# "Memory budget" shows a size larger than this machine. The process limit itself is
# MemoryHigh=/MemoryMax= in the unit below.
# APP__SERVER__MEMORY_LIMIT_MB=4096
# Query threads. Auto: threads per query from the usable CPUs (at most 4), 4 queries at once.
# On a small container with a low process limit, lower them; the startup line "Queries"
# shows the peak thread count to compare with the limit.
# APP__SERVER__QUERY_THREADS=2
# APP__SERVER__MAX_CONCURRENT_QUERIES=2
PYTHONUNBUFFERED=1
```

```bash
chown root:remnant /etc/remnant/remnant.env && chmod 0640 /etc/remnant/remnant.env
```

`/etc/systemd/system/remnant.service`:

```ini
[Unit]
Description=Remnant log search
After=network-online.target
Wants=network-online.target

[Service]
User=remnant
Group=remnant
# Read rsyslog's 0640 root:adm files without running as root
SupplementaryGroups=adm
EnvironmentFile=/etc/remnant/remnant.env
WorkingDirectory=/var/lib/remnant
ExecStart=/opt/remnant/backend/.venv/bin/app-server
Restart=on-failure
RestartSec=5
# Memory limit for the whole service (D80). Past MemoryHigh the kernel reclaims and slows
# the service; past MemoryMax it ends it and systemd restarts it. Set them to fit this
# machine: these are for 8 GB. Use absolute sizes in a container (LXC): there a percentage
# can be of the host's memory. Percentages (80%, 90%) suit full VMs and bare metal only.
MemoryHigh=6G
MemoryMax=7G

NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
PrivateDevices=true
ReadWritePaths=/var/lib/remnant
CapabilityBoundingSet=
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
LockPersonality=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectKernelLogs=true
ProtectControlGroups=true
ProtectClock=true
ProtectHostname=true
ProtectProc=invisible
RestrictNamespaces=true
RestrictRealtime=true
RestrictSUIDSGID=true
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallFilter=~@privileged
UMask=0027

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload && systemctl enable --now remnant
systemctl show -p MemoryHigh -p MemoryMax remnant   # bytes; must be below this machine's memory
journalctl -u remnant | grep -A1 "one-time link"
journalctl -u remnant | grep "SHA-256"
```

Open the link and create the administrator, as above.

### A local model on the same machine

To run Ask with Ollama on this machine with no GPU (for example 4 vCPU and 8 GB), see [ask-on-cpu.md](ask-on-cpu.md): it lowers this unit's memory limits and the app's memory budget to make room for the model.

### Updating

Before a major update, take a snapshot of the VM or container if your platform supports it; the rollback command only covers versions installed after this one.

Ask's time limit stays 90 seconds after an update unless an Admin changes it in Settings > AI providers (Ask time limit). CPU-only local models may need 240 s or more.

Run the update script as root; never fetch or merge by hand first. It fetches `main` from `origin` and stops there if the fetch fails, or if the build the service last ran is already `origin/main` (it says which). It keeps that commit in `/var/lib/remnant/installed_commit`, written by root (root:root, 0644) only after the service came up, and ignored if anything else could have written it, so a checkout moved by hand, or an update that failed partway, is built on the next run even with nothing new to fetch. Otherwise it stops the service, moves to `origin/main` and checks HEAD matches it, rebuilds the web UI, syncs the Python packages, makes `/opt/remnant` readable by the service user, starts the service, and prints the startup lines. Database migrations run on start.

```bash
sudo sh /opt/remnant/scripts/update-systemd.sh
# With AIDE installed: check first, update, then re-baseline (see File integrity):
sudo sh /opt/remnant/scripts/update-systemd.sh --aide
```

The same steps by hand:

```bash
umask 022                                  # whatever your shell had (an openssl step may leave 077)
systemctl stop remnant
cd /opt/remnant && git pull --ff-only
cd frontend && pnpm install --frozen-lockfile && pnpm build
cd ../backend && UV_PYTHON_INSTALL_DIR=/opt/remnant/.python uv sync --frozen --no-dev
chmod -R a+rX /opt/remnant
systemctl start remnant
journalctl -u remnant -n 20 -o cat          # look for "listening on"
git -C /opt/remnant rev-parse HEAD > /var/lib/remnant/installed_commit   # once it is up
chown root:root /var/lib/remnant/installed_commit && chmod 0644 /var/lib/remnant/installed_commit
```

| What you see | Cause | Fix |
|---|---|---|
| `error: user remnant cannot read /opt/remnant/...` in the journal | The update ran with umask 077, so new files are readable by root only | `chmod -R a+rX /opt/remnant`, then `systemctl start remnant`; the script does this every time |
| `status=203/EXEC` and `Permission denied` on `.venv/bin/app-server` | Same, on the program itself, so systemd cannot start it at all | Same fix |

After an update, re-baseline any file integrity monitor that watches `/opt/remnant` (see below), or every updated file shows as changed.

### Rolling back

If an update breaks something, put the install back on the version it ran before that update:

```bash
sudo sh /opt/remnant/scripts/update-systemd.sh --rollback
# With AIDE installed: check first, roll back, then re-baseline:
sudo sh /opt/remnant/scripts/update-systemd.sh --rollback --aide
```

An update that fails part way leaves a known state. If the build fails (of an update, or of a rollback), the script goes back to the version the service last ran, rebuilds it, and starts it; nothing else is needed. If the new version was built but did not start, the script says so and `--rollback` returns to the version that was running before that update.

Every successful update, and an update whose new version was built but did not start, keeps the commit it replaced in `/var/lib/remnant/previous_commit`, under the same rules as `installed_commit` (written by root, root:root 0644, ignored otherwise). The rollback stops the service, checks that commit out (detached) and checks HEAD matches it, rebuilds the web UI and the Python packages as an update does, starts the service, prints the startup lines, and ends with `Rolled back remnant from <newer> to <older>.` If the service does not come up, the records stay as they were and the same command can be run again.

| What you see | Meaning |
|---|---|
| `No previous version is recorded` | No update has finished with this script yet. The update that installs this version runs the script it replaces, so the first rollback target is recorded by the update after that. Nothing was changed |
| `has uncommitted changes` | Tracked files in `/opt/remnant` were edited by hand (`git -C /opt/remnant status`). Commit or discard them first. Nothing was changed |
| `Already rolled back from <newer> to <older>` | It goes back one update only. A second rollback is refused rather than swapping back to the newer build without the update's fetch and checks. Nothing was changed |
| `meta.schema_newer` warning in the startup lines | Expected after a rollback: the database has changes from the newer version (below) |

To roll forward once a fix is on `main`, run the update script as usual. It moves the checkout back onto `main` and records the rolled-back version as the previous one again. To go back further than one update, use the steps by hand above with `git checkout --detach <commit>` in place of `git pull --ff-only`.

### What rolling back does to your data

Rolling back changes the code only. The data folder (events, the settings database, keys, certificates) stays as it is.

- **Database changes.** Migrations only ever add tables and columns, and there are no downgrade steps. The older version starts on the newer database, finds every change it knows already applied, leaves the newer tables and columns alone, and logs `meta.schema_newer` with version numbers only.
- **What the newer version added stays.** New settings, tables, and columns stay in the database unused, and are in use again after rolling forward. Events the newer version wrote stay in the lake and remain searchable.
- **Sources of a kind the older version does not know** (a connector added by the newer version) are skipped with a `sources.unknown_kind_skipped` warning: not ingested, not shown on Sources, still kept with their retention. Versions from before the rollback command instead stop ingest for every source when they meet one, so before going back that far by hand, remove those sources first.
- **Backups.** A backup made on the newer version is refused by the older version's restore ("This backup is from a newer version"). Restore it after rolling forward. Scheduled backups stay in the backup folder; a version without them makes and deletes none until you roll forward ([backup.md](backup.md#backups-and-rolling-back)).

Lost the administrator password:

```bash
sudo -u remnant sh -c 'set -a; . /etc/remnant/remnant.env; set +a; cd /var/lib/remnant && exec /opt/remnant/backend/.venv/bin/app-admin "$@"' app-admin reset-password <username>
```

### Firewall examples

Allow port 8080 only from the people or the proxy nodes that need it (addresses are examples):

```bash
# firewalld
firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=192.0.2.10/32 port port=8080 protocol=tcp accept'
firewall-cmd --reload
# ufw
ufw allow from 192.0.2.10 to any port 8080 proto tcp
```

Docker installs: Docker publishes ports through its own rules, which can bypass firewalld and ufw. Check from a host that should be refused that the port does not answer, or publish on one address only (`APP_BIND`).

### File integrity monitoring

AIDE, Wazuh syscheck, and similar tools: skip the parts of the data folder that change constantly, and `node_modules`, which every update rewrites. Keep watching the rest of `/opt/remnant`, `/etc/remnant`, the unit file, and the data folder's `tls/`. The data folder has the app's own integrity checks ([integrity.md](integrity.md)).

With AIDE installed (`/etc/aide/aide.conf.d` present), every run of `update-systemd.sh` writes these rules to `/etc/aide/aide.conf.d/90_aide_remnant` and says so when it writes or replaces the file. The data folder comes from `APP__PATHS__DATA_DIR` in `/etc/remnant/remnant.env`, so a moved data folder gets matching rules. The name has no dot, so Debian and Ubuntu read it. To see them: `sh /opt/remnant/scripts/update-systemd.sh --print-aide-rules`.

```
!/var/lib/remnant/lake(/|$)
!/var/lib/remnant/rollup(/|$)
!/var/lib/remnant/tmp(/|$)
!/var/lib/remnant/enrichment(/|$)
!/var/lib/remnant/spool(/|$)
!/var/lib/remnant/meta\.sqlite
!/var/lib/remnant/backups/.*
=/var/lib/remnant/backups$ p+u+g
=/var/lib/remnant$ p+u+g
!/opt/remnant/frontend/node_modules(/|$)
```

| Path | Rule | Why |
|---|---|---|
| `lake/`, `rollup/`, `meta.sqlite` (and its `-wal`) | Skipped | Written all day; covered by the app's own hash chain and audit chain |
| `tmp/` | Skipped | Query overflow, emptied at start |
| `enrichment/` | Skipped | GeoIP and threat intel files that update on their own |
| `spool/` | Skipped | Messages from the syslog listener and the OpenTelemetry receiver, waiting to be ingested; written and emptied all day |
| `backups/` contents | Skipped | Scheduled backups ([backup.md](backup.md)) write a new archive every night and prune old ones. The `backups/` folder and the data folder themselves stay watched for owner, group, and mode. If you added your own file for this (for example `/etc/aide/aide.conf.d/90_remnant`), you can delete it |
| `frontend/node_modules` | Skipped | About 16,000 files, rebuilt from the lockfile by every update; most of the AIDE database |
| `tls/` | Watched | The server's key and certificate |
| `backend/.venv`, `.python`, `backend/app`, `frontend/dist` | Watched | The code and runtime the service runs |
| `.git` | Watched | The update script runs git as root, so a changed hook would run on the next update |
| `/etc/remnant`, `/etc/systemd/system/remnant.service` | Watched | Settings and the unit |

Then update with `--aide`. It first writes the rules file above, so the check always runs with this install's current rules (a rules file left by an older update, or edited by hand, is replaced before the check, not after). Before changing anything else, it runs `aide --check` against the current baseline and prints how many files were added, removed, and changed, with the changed paths outside `/opt/remnant`:

| What the check finds | What `--aide` does |
|---|---|
| No changes, or changes only in `/opt/remnant`, the script's own rules file (`/etc/aide/aide.conf.d/90_aide_remnant`), and `/var/lib/remnant/installed_commit` | Updates, then re-baselines with `aideinit -y -f` |
| Changes anywhere else, including any other file under `/etc/aide` (a new rules file could hide later changes) | Stops before touching anything: "AIDE found changes not made by this update". Review them (`aide --check`), then re-run with `--aide-accept` |
| AIDE cannot check (no baseline yet, a config error) | Stops; fix AIDE, or re-run with `--aide-accept` to create the baseline |
| Nothing to update | Reports the check, and does not re-baseline: no update explains any change. `--aide-accept` re-baselines after you have reviewed |

The changed paths are listed with those under `/etc`, `/usr`, `/opt`, and `/var/lib` first, then the rest, up to 25; past that, a count per top folder follows (for example `/run: 640 entries`), so a busy folder cannot push an important path out of view.

Folders the operating system rewrites all the time make every check noisy. The update script does not change AIDE rules outside its own file; if your distribution's rules watch them, add your own file, for example `/etc/aide/aide.conf.d/85_local_volatile`:

```
!/run(/|$)
!/tmp(/|$)
!/var/tmp(/|$)
!/var/log/aide(/|$)
```

Adding it is a change under `/etc/aide`, so the next `--aide` run stops once; review it and re-run with `--aide-accept`.

The update only changes the permissions of files that need them to be readable by the service, so files whose permissions were already right are not reported as changed. The app likewise leaves the data folder's `.key` alone unless its permissions were loosened.

A baseline is only ever taken after a check you have seen, never silently. Replace any hand-made rule for Remnant (a bare `!/var/lib/remnant` also hides `tls/`). Other tools (Wazuh syscheck, Tripwire): skip the same paths in their own syntax.

## After install

| Step | Where |
|---|---|
| Invite analysts and auditors (each gets a single-use invite link) | **Users and access** |
| Add sources: files under the allowed folder, or Loki | **Sources** |
| Group sources and grant groups to people; ungrouped sources are visible to administrators only | **Users and access > Source groups** |
| Optional: a local model for Ask | **AI providers** (keep sources **Local only** unless you choose otherwise per source) |
| Optional: Sigma rules | **Detection rules > Import SigmaHQ core rules** (downloads the pinned release on click, or upload its `sigma_core.zip` offline), or **Import rules** from the rules folder |
| Optional: alert targets for schedules and rules | **Alert targets** |
| Optional: sign-in with Microsoft Entra ID or another OIDC provider | [sso-entra.md](sso-entra.md) |
| Recommended: an alert when a source stops sending | [quiet-sources.md](quiet-sources.md) |

### Retention for Monthly reports

A Monthly report can be made for a month only while every source it reads still keeps that whole month, so each source needs at least **38 days** of retention (about a quarter more disk than the default 30, at which no month is ever whole). Nothing changes retention on its own: on **Sources**, use **Change** next to Retention for each source (audited `source.retention_change`; the nightly cleanup applies it).

A raise brings no removed day back. The month before it stays lost, and the month in which you raise it is the first whole one only when its first days were still kept: from 30 days, raise by about the 28th. The report's own check reads what the cleanup really removed, not the setting, and `GET /api/reports` lists the sources you read that keep fewer than 38 days.

### Backups and restore

The server backs up the data folder every day at 02:15 (install time zone) and keeps 14; change the time and count under **Settings > About and licenses > Backups**, and check **Settings > System** for the last run. A backup holds the event lake, settings, users, the audit log, and `.key`, which encrypts stored passwords and tokens: without it those secrets cannot be read back. It does not hold the settings file or the code.

| Install | Backups are in | Restore one (stop the server first) |
|---|---|---|
| systemd | `/var/lib/remnant/backups` | `systemctl stop remnant`, then `app-admin restore --replace /var/lib/remnant/backups/<file>` as the `remnant` user (full command in [backup.md](backup.md#restoring-a-scheduled-backup)), then `systemctl start remnant` |
| Docker Compose | `/srv/data/backups` in the `app-data` volume | `docker compose stop app`, `docker compose run --rm --no-deps app app-admin restore --replace /srv/data/backups/<file>`, `docker compose start app` |

The previous contents move to `.before-restore-<time>/` in the data folder; delete it once the server looks right. Copy the backup folder off this machine too (`APP__BACKUP__DIR` can point at a mounted share). A rollback (above) changes the code only and a restore changes the data only; after rolling back, restore only a backup made by that version or earlier. Details: [backup.md](backup.md).

### Power loss and the settings database

The settings database (`meta.sqlite`: settings, users, schedules, and the audit log) uses SQLite's write-ahead log with `synchronous = NORMAL` (D145). A commit is written to `meta.sqlite-wal` without waiting for the disk, which keeps page loads fast on networked storage (Ceph, NFS, iSCSI).

| Event | What can be lost |
|---|---|
| The server process crashes or is killed | Nothing: every finished change is in the log |
| Power loss, a host or VM crash, or a kernel panic | The last changes made before it, typically the last second or two: settings edits, schedule results, and audit rows |
| Either | The database is never left damaged, and the audit chain stays verifiable (Health > Integrity) |

If losing the last audit rows on power loss is not acceptable, run the VM on storage with power-loss protection (a battery-backed or capacitor-backed write cache), or on a UPS that shuts the VM down cleanly. Keep `meta.sqlite`, `meta.sqlite-wal`, and `meta.sqlite-shm` together; use `app-admin backup` rather than copying the files.
