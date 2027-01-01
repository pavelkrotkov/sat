# Backing up a learner

Run from the repository root. Use a full ID from `satprep profile list`.
Schedule one invocation per ID, including learners with no attempts. Run one
backup at a time per learner. The existing `deploy/backup.sh` and its timer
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
recorded history and no retained nonempty generation. Databases predating
owner binding require explicit ownership verification before backup. Never
stamp an unknown database based solely on its directory name.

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
