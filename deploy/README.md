# Serving satprep on a home-network box

For households, follow the [rollout checklist](../docs/rollout.md) through
local verification, then use `sudo deploy/install.sh --household` for the
listener and daily timer. Check [job status, transfers and retries](../docs/rollout.md#nightly-maintenance)
and rehearse [household recovery](../docs/profile-backup.md#household-recovery).
The seed, default installer, backup and restore below are single-user procedures.

Runbook for an always-on Linux machine on a trusted local network. The serving
box owns `data/satprep.db`; do not maintain a second writable copy because
attempt/spacing histories are not mergeable.

## First-time setup

```sh
sudo apt install -y git sqlite3 avahi-daemon
curl -LsSf https://astral.sh/uv/install.sh | sh
mkdir -p ~/dev && git clone https://github.com/pavelkrotkov/sat ~/dev/sat
cd ~/dev/sat && uv sync --frozen
```

Use the serving box's actual hostname (Avahi normally advertises
`<hostname>.local`) or another resolvable DNS name/IP:

```sh
export SATPREP_HOST=server-hostname.local
ssh "$SATPREP_HOST" 'mkdir -p ~/dev/sat/{data,outputs,artifacts}'
rsync -avz data/satprep.db              "$SATPREP_HOST:dev/sat/data/"
rsync -avz outputs/wrong_questions.json "$SATPREP_HOST:dev/sat/outputs/"
rsync -avz artifacts/                   "$SATPREP_HOST:dev/sat/artifacts/"
```

The remote paths are intentionally relative to the remote home directory; a
local `$HOME` must not be expanded into an rsync/ssh target.

Install the units:

```sh
sudo -E deploy/install.sh
```

`SATPREP_BIND`, `SATPREP_PORT`, and `SATPREP_SERVICE_USER` override the service
defaults. Avahi provides the machine's normal `<hostname>.local` mDNS name.

## Keeping the corpus current

Profile sync updates only the selected learner. The legacy service reads a
separate database. Before expecting synced items in the web app, finish
household setup, set `SATPREP_FAMILY=1` in the serving unit, restart the
service and verify the learner ID on the household sign-in screen.

Use one dedicated source directory per learner. Keep the scraper's
`outputs/wrong_questions.json`, `artifacts/html/` and `artifacts/images/`
together inside it. After verifying the account, put the learner's full ID
(from the server's `satprep profile list`) alone in a file named `profile_id`
at the source root. Keep that marker with the source across retries. A
scrape cannot identify its owner independently of this operator check.

```sh
export SATPREP_HOST=server-hostname.local
deploy/sync-to-server.sh "$id" "$source"
# Verify the remote nickname, full ID and destination before applying.
deploy/sync-to-server.sh "$id" "$source" --apply
```

The server needs an installed `.venv`. Set `SATPREP_USER` or
`SATPREP_REMOTE_DIR` to override the login or relative repo path (`dev/sat`).
Each run checks the destination before transfer. With a nonempty SQLite WAL,
preflight temporarily copies the database and WAL under `data/profiles/`
to avoid changing live shared memory. Retry if a write interrupts this check.
Apply uses Python 3 on the
source machine to name a fresh batch within the learner's `imports/bluebook/`.
Only after a successful copy and source check does the server switch
`current` to the new batch and run ingest and analysis. Repeat after an
interruption. Incomplete and older batch directories stay local and consume
space, including in backups. No database is transferred.

Track disk usage before each large sync. Stop sync, maintenance and writers
before reviewing old batches. Verify the source owner and `current`, and
retain the active and previous known-good batches. Only after confirming a
verified off-host backup and no transfer in progress, remove explicitly
identified obsolete or interrupted batches under that ID. Never remove the
owner marker, current pointer, active directory or private question images.
If the pointer or owner is uncertain, preserve the batches for inspection.

Choose one layout per learner in `data/profiles/<id>/imports/bluebook/`.
Local maintenance reads the marked source directly from this directory.
Sync manages its own `batch-<id>/` directories and a `current` pointer.
A direct `outputs/wrong_questions.json` blocks sync, and ingest and repair
refuse mixed layouts. On the server run:

```sh
uv run python -m satprep.maintenance check "$id"
uv run python -m satprep.maintenance ingest "$id"
uv run python -m satprep.maintenance repair "$id"
uv run python -m satprep.maintenance analyze "$id"
uv run python -m satprep.maintenance export "$id" snapshot.jsonl
uv run python -m satprep.maintenance restore "$id" snapshot.jsonl
```

To initialize or refresh a clean bank without reading Bluebook inputs, use
`uv run python -m satprep.provision init "$id" "$bank"` or replace `init`
with `refresh`. Bank updates, ingest and repair automatically export the
committed corpus to the learner's `exports/learner-corpus.jsonl`. Export and
restore accept a filename within that directory and default to this file.
Keep the private images alongside the workspace. Learner archives include
a profile and checksum trailer. Unbound legacy archives are rejected.

Corpus restore adds missing questions, tags and Bluebook placements.
It leaves existing questions alone and cannot recover attempts, sessions,
benchmark exposure or images. For learner progress use a verified
`satprep.profile_backup` generation instead.

## Backups

`satprep-backup.timer` runs `deploy/backup.sh` nightly and retains 30 days of
gzipped database snapshots in the gitignored `backups/` directory. The script
uses SQLite `.backup` and `integrity_check` rather than copying a live WAL file.

Keep an off-box recovery copy, including figures referenced by the corpus:

```sh
rsync -avz "$SATPREP_HOST:dev/sat/backups/"          ~/satprep-backups/
rsync -avz "$SATPREP_HOST:dev/sat/artifacts/images/" ~/satprep-backups/images/
```

Restore with the service stopped and remove newer WAL sidecars before opening
the snapshot:

```sh
sudo systemctl stop satprep
rm -f data/satprep.db-wal data/satprep.db-shm
gunzip -c backups/satprep-<stamp>.db.gz > data/satprep.db
sudo systemctl start satprep
```

## Network safety

The web UI has no authentication. `satprep serve` therefore binds loopback by
default. Do not expose it directly to the internet; use a trusted private
network or an authenticated overlay/reverse proxy if remote access is needed.

## Checks

```sh
systemctl status satprep
journalctl -u satprep -f
systemctl list-timers satprep-backup
ls -lh backups/
sqlite3 data/satprep.db "SELECT COUNT(*) FROM attempts;"
```
