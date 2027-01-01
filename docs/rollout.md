# Two learners on a trusted network

Keep one authoritative host. Rehearse in a clean checkout with synthetic
inputs before any separately approved migration. Never publish private
records, questions, reports, paths, PINs or cookies as release evidence.

## Release check

Run the [project gates](../AGENTS.md) on the integrated revision. Record the
revision, commands, pass counts and failures in the release review. To repeat
the deployment and cross-feature checks separately, run

```sh
uv run pytest -q tests/test_rollout.py tests/test_household.py tests/test_profiles.py tests/test_adopt.py tests/test_deploy_assets.py tests/test_maintenance.py tests/test_profile_reports.py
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

## Install or upgrade on Linux

After local verification stop the listener and any existing household timer
and jobs. Review existing systemd overrides. Use the unprivileged owner of
the checkout, private data and installed uv. Use simple absolute paths
without spaces or shell metacharacters. Run from the serving checkout.

```sh
sudo deploy/install.sh --household
systemctl cat satprep.service satprep-household.service
systemctl is-active satprep.service
systemctl list-timers --all satprep-household.timer satprep-backup.timer
sudo systemctl start satprep-household.service
.venv/bin/python -m satprep.household status
```

The installer disables the legacy timer if present, syncs the bank extra,
and restarts the household listener and persistent daily timer. Confirm
loopback binding, service owner, private writable paths, household flag,
and no legacy schedule. Verify the picker, closed legacy admin routes and
both clients after restart. Before setting an explicit private
`SATPREP_BIND`, restrict the port to trusted devices. Plain HTTP exposes
PINs and cookies. Never forward the port publicly.

## Nightly maintenance

Every run discovers full IDs again, including learners with no attempts.
It runs [reports](profile-reports.md) before [profile backups](profile-backup.md),
then snapshots household credentials and roster separately. Check the
private `status` output against `.venv/bin/satprep profile list`. Each job
retains its latest result and UTC success and failure times when available.
Treat a lingering running result after exit as interrupted. Any failure
returns nonzero. Other owners continue. Never publish status or private logs.

For off-host copies, mount a trusted encrypted volume, for example at
`/mnt/vault`, and provision an owner-only directory (0700) immediately
inside it. Verify mount identity before enabling transfers. With
`sudo systemctl edit satprep-household.service`, replace the sample paths
with the real absolute paths from the unit and volume.

```ini
[Service]
ReadWritePaths=-/mnt/vault/sat
ExecStart=
ExecStart=/srv/sat/.venv/bin/python -B -m satprep.household run --replica /mnt/vault/sat
```

Reload systemd, start the job and check the replica before relying on it.
Without this option, snapshots stay local. A missing mount, invalid copy
or conflicting generation fails transfer without replacing prior copies.
Repair the cause (for example restore a missing figure from the same ID's
verified snapshot, or reconnect the mount). Run as the service owner.

```sh
.venv/bin/python -m satprep.household retry --replica /mnt/vault/sat
.venv/bin/python -m satprep.household status
```

To switch back to local-only operation, remove the replica override, reload
systemd and omit `--replica` on manual runs. Earlier transfer results stay
visible. Compare the last successful transfer generation with the current
backup generation to see what is off-host. Retry revisits failed or
interrupted jobs. With `--replica` it also sends the latest verified
generation if a matching transfer has yet to succeed.
After a delayed report succeeds, run a fresh cycle to capture it. Check
that every ID and the family snapshot have a verified generation before
retiring a recovery set. See [recovery and retention](profile-backup.md#household-recovery).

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
