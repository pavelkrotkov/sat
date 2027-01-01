# Two learners on a trusted network

Keep one authoritative host. Rehearse in a clean checkout with synthetic
inputs before any separately approved migration. Never publish private
records, questions, reports, paths, PINs or cookies as release evidence.

## Release check

Run the [project gates](../AGENTS.md) on the integrated revision. Record the
revision, commands, pass counts and failures in the release review. To repeat
the deployment and cross-feature checks separately, run

```sh
uv run pytest -q tests/test_rollout.py tests/test_profiles.py tests/test_adopt.py tests/test_deploy_assets.py tests/test_maintenance.py tests/test_profile_reports.py
```

The rehearsal compares the full dashboard before and after adoption, provisions
a clean learner, restarts the ASGI app with both sessions open, submits answers
concurrently and completes the introduction. It checks private reports and a
one-learner restore. A later answer changes the adopted dashboard. Recovery
reopens it at the backup baseline, revokes access and preserves peer database bytes.
Deployment tests exercise the service command, shell guards and simulated
SSH/rsync. Verify real unit settings, timers and network reachability separately
on the approved host.

## Preflight and local verification

1. Restrict host access to the operator. Keep HTTP on loopback during setup.
   Leave `SAT_REPORT_LLM` unset. Stop all writers and sync sources. On an
   existing systemd installation disable and stop `satprep-backup.timer`,
   stop `satprep-backup.service` and `satprep.service`, and check cron and
   other schedulers for legacy exports, imports and reports.
2. Confirm the serving path, owner and schema. Record baseline counts,
   dashboard, open drill position, reports and figures privately. Verify
   an offline recovery copy of the entire stopped installation. Allow space
   for adoption, staging and retained generations.
3. From the serving checkout, with `uv` on PATH, run
   `uv sync --frozen --extra bank` and activate the environment with
   `source .venv/bin/activate` for commands in the linked guides.
   Follow [adoption](adoption.md), including preview and explicit ID. Compare
   the published learner with baseline before new answers. Run
   `uv run --frozen --no-sync satprep profile create Fresh` for the second learner. Record both full IDs
   from `uv run --frozen --no-sync satprep profile list`. [Build the clean bank](clean-bank.md) and
   [initialize and preview](provision.md) the fresh ID. Require six available
   training items per domain before offering the introduction.
4. Run `SATPREP_FAMILY=1 uv run --frozen --no-sync satprep serve`. On the host open
   `http://127.0.0.1:8765/` and set a private 6–12 digit parent PIN.
   In Parent, assign distinct PINs to the existing IDs. Use separate browser
   profiles. Verify the adopted history, figures and resume link, and the
   fresh introduction. Reset a learner PIN in Parent and verify prior sessions
   lose access. Sign out before switching devices or users. A lost parent PIN
   has no self-service reset. Protect the stopped household credential store
   separately and keep access closed if it cannot be recovered.
5. [Back up each ID](profile-backup.md) including zero-attempt learners.
   Keep verified generations off the host under private access controls.
   Rehearse an offline restore in isolation. Check counts, open answers,
   reports and images, confirm the other learner is unchanged and require
   a fresh login for the restored ID.

## Install just the serving unit on a clean Linux host

After local verification stop the test listener. Skip the single-user installer.
Run the following from the serving checkout as its unprivileged owner, with
`uv` on PATH. Use absolute paths containing only letters, digits, dots,
underscores, slashes and hyphens. Keep the initial binding on loopback.
The unit requires both writable directories to exist before it starts.

```bash
set -eu
umask 077
uv sync --frozen --extra bank
mkdir -p data exports
unit=$(mktemp "$PWD/data/satprep.service.XXXXXX")
sed -e "s|__DIR__|$PWD|g" -e "s|__USER__|$(id -un)|g" \
    -e "s|__UV__|$(command -v uv)|g" -e 's|__HOST__|127.0.0.1|g' \
    -e 's|__PORT__|8765|g' -e '/^\[Service\]$/a Environment=SATPREP_FAMILY=1' \
    deploy/satprep.service > "$unit"
cat "$unit"
```

Review the paths, service account, household flag and command. Confirm there
are no leftover placeholders. Install only this file on the clean host.

```bash
sudo install -m 0644 "$unit" /etc/systemd/system/satprep.service
sudo systemctl daemon-reload
sudo systemctl enable --now satprep.service
systemctl cat satprep.service
systemctl is-active satprep.service
systemctl list-timers --all satprep-backup.timer
```

The legacy backup service and timer should be absent. If previously installed,
run `sudo systemctl disable --now satprep-backup.timer` and
`sudo systemctl stop satprep-backup.service` before setup. Check that the
picker opens locally and the legacy admin page returns 404. Use the reviewed
unit with the approved private interface in place of loopback only after
applying the network restrictions below.

## Cutover and jobs

For an existing service, stop the test listener. Only after checks pass, set
`Environment=SATPREP_FAMILY=1` under `[Service]` in the serving unit override.
Inspect the effective bind address and writable data path. Restrict the port
to trusted devices before starting. Plain HTTP exposes PINs and cookies.
Never forward the port publicly. Reload systemd, restart the service, check
the household picker and verify that unauthenticated legacy routes stay closed.
Check both clients again after restart.

Schedule [profile backups](profile-backup.md) and [reports](profile-reports.md)
per full ID. Verify the first run and retained output for every learner.
Use [profile sync](../deploy/README.md#keeping-the-corpus-current) with a
verified source marker and preview. Use `uv run --frozen --no-sync python -m satprep.maintenance` for
per-ID ingest, repair, analysis and corpus operations. A corpus archive alone
cannot restore practice history.

The single-user installer, backup job, unscoped CLI and legacy web service
are blocked by the family flag, household database, nonempty registry or
profile backup tree. Keep the legacy timer disabled. Use `uv run --frozen --no-sync satprep profile`
for stats and practice, and pass `--profile ID` to review, explain and reports.
Household mode excludes legacy admin, benchmarks, shared KB coaching, direct
question-bank fetching, unscoped Bluebook audits and CLI remediation.

## Stop and roll back

On any discrepancy stop access and writers. A preview or failed publication
with only an empty registry and retained adoption snapshot leaves single-user
startup available. Inspect and retry using the same ID before resuming writes.
After publication use the [verified pre-adoption recovery](adoption.md#rollback-before-new-practice)
in a separate clean single-user installation. Never delete household markers
to bypass the guard. Check the baseline offline before resuming one service.
After new practice, preserve every workspace and recovery generation. Restore
only the affected learner where possible. The original snapshot lacks newer
answers, so reconcile them before any full rollback.
