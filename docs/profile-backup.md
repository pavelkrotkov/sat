# Backing up a learner

Run from the repository root. Use a full ID from `satprep profile list`.
The [household timer](rollout.md#nightly-maintenance) covers all IDs,
including learners with no attempts. Avoid overlapping manual backups. The existing `deploy/backup.sh` and its timer
continue to cover only the single-user installation.

```sh
uv run python -m satprep.profile_backup backup "$id" --keep 30
```

Record the printed generation path. Under `data/profile-backups/<id>/`,
each generation name contains a sequence number followed by the attempt count.
The default retention is 30 verified generations per learner. Keep these
directories private. They contain the nickname, practice history and all
personal files in plain text. Local copies share the source disk's failure
risk. For disk recovery, protect the complete backup tree separately.

SQLite writers can continue during backup. The command snapshots committed
state through SQLite, verifies ownership, integrity, registered reports and
question images, and compares file checksums. If a file changes during the
copy, retry after that operation finishes. A failed verification leaves all
older copies in place. A zero count is accepted only for a database with no
recorded history and no retained nonempty generation. Backup never adds or repairs ownership metadata.

## Enroll an older workspace once

Only the local operator should enroll workspaces created before owner
binding was introduced. Stop the server, scheduled jobs and CLI writers.
Independently confirm the full profile ID, database path and expected
attempt count against trusted records for that learner. A nickname or
directory name alone cannot establish who owns an unbound database.
Use zero only if you know the learner has never practiced. If you cannot
verify the history, stop and recover from a trusted copy.

Set `id`, `database` and `attempts` to those verified values. The database
must be the existing `data/profiles/<id>/satprep.db` for that ID.

```sh
uv run python -m satprep.profile_backup enroll "$id" --database "$database" --expected-attempts "$attempts"
uv run python -m satprep.profile_backup backup "$id"
```

Enrollment records the ID and enables history tracking in one transaction.
It refuses existing backups, any existing ownership metadata, and count
or path mismatches. Never remove those safeguards to force enrollment.
An unbound database has no record of previously deleted attempts, so the
independent history check matters.

## Offline recovery

Stop the server, scheduled jobs and CLI writers. Choose the matching
generation directory printed by backup. After disk loss, first return the
generation to its original location under `data/profile-backups/<id>/`.
Use a trusted copy from the same schema version. The manifest detects
accidental damage and does not authenticate an untrusted source.

```sh
uv run python -m satprep.profile_backup restore "$id" "$generation"
uv run satprep profile list
uv run satprep profile stats "$id"
```

Restore verifies the staged files before switching directories. It retains
any displaced workspace privately under `data/profiles/.before-<id>-<suffix>`.
If power fails during the switch, leave services stopped, inspect the
retained directory and repeat the restore from the verified generation.
The restored ID and nickname recreate that learner's registry entry. To
rebuild a lost registry, repeat once for each ID. Check nicknames and counts
before restarting services. An open drill resumes from its saved answers.

Restore invalidates the selected learner's access marker. Require a fresh
login. Household credentials in `data/family.db` and login markers under
`data/access/` stay outside learner snapshots. Household credentials need
separate recovery after loss of the entire installation.

## Household recovery

Keep data and replicas outside version control, under private access.
Snapshots contain plain-text history, reports, figures and private imports.
The separate `data/profile-backups/family/` generations hold a roster
and PIN verifiers with logins cleared. Encrypt and protect these as
credentials. Local jobs retain 30 verified generations per owner. Monitor
space including [old Bluebook batches](../deploy/README.md#keeping-the-corpus-current).
Replica generations never expire automatically. After a successful restore
rehearsal, retire old sets according to your retention policy, preserving
at least the current and previous complete verified sets.

Stop writers, sync and all three units before restoring. For one damaged
learner use [offline recovery](#offline-recovery) above. For disk loss
use a clean checkout of the matching revision and a provisioned environment.
Return the trusted replica's owner directories under `data/profile-backups/`,
including `family/`. Do not copy access markers, job status or live databases.
Check the chosen family generation's `owners.json` against your private roster.
Select one verified generation per full ID. The snapshots are independent,
so compare counts and timestamps with trusted records before choosing.

```sh
umask 077
.venv/bin/python -m satprep.profile_backup restore-registry "$family_generation" "$first_generation" "$second_generation"
.venv/bin/satprep profile list
.venv/bin/satprep profile stats "$first_id"
.venv/bin/satprep profile stats "$second_id"
```

The command checks the complete staged set before publication. It refuses
an existing registry or household credentials. If interrupted, keep access
closed and repeat in another clean location from the retained copies.
Verify both identities, counts, open drills, current reports and figures
locally. Require fresh parent and learner logins and reset PINs changed
since the snapshot. Keep the old host offline. Only resume one installation
after verification. If verification fails, retain both copies and repeat
with the previous verified set, reconciling newer activity before cutover.
