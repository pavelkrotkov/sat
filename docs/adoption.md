# Rehearse adoption of one existing learner

Use synthetic data only until the rollout rehearsal passes. Run from the
serving checkout using its Python environment. Confirm the service's actual
database path and its sole owner independently. A nickname is a display label.
Check that the single-user database is on this build's schema and contains
the expected attempts. Stop the service and pause report, import, export,
sync and other writers through verification. Allow space for two copies.

```sh
source_db="$PWD/data/satprep.db"
python -m satprep.adopt --source "$source_db" --nickname Example
```

The dry run reserves the SQLite writer lock, snapshots committed data including
the WAL via SQLite backup, and checks integrity, foreign keys, registered
reports, question figures and file hashes. It discards its staging directory.
Check the printed paths and counts. Stop on any discrepancy. Repeat with the
printed new profile ID, for example

```sh
python -m satprep.adopt --source "$source_db" --nickname Example --apply "$id"
satprep profile stats "$id"
```

Set `id` to the printed 32-character value first. Apply repeats validation,
retains a private `data/legacy-adoption/learner/` with a sibling SHA-256
inventory, then publishes a separate verified directory under `data/profiles/`.
It copies `data/reports`, `artifacts/images`, `imports` and `exports`. Retain
the original installation including raw sources, configuration and knowledge
base separately. Keep the snapshot offline and private. Do not open its
database directly. This command does not change service routing.

Compare dashboard, history, open drill, reports and figures before allowing
new writes. A retained snapshot or existing target blocks repeat adoption.
On failure keep writers stopped while inspecting the printed paths. Do not
remove the snapshot or create a replacement learner to bypass the guard.

## Rollback before new practice

Stop profile access. Resume the unchanged single-user installation. To
rehearse recovery even if the original is unavailable, run from the checkout
holding the snapshot with a **new**, unused destination

```sh
python -c 'from pathlib import Path; from satprep.adopt import restore_legacy; restore_legacy(Path("data/recovered"))'
```

This verifies the inventory and restores the single-user data layout.
Use that root with a clean copy of the same application and original supporting
files. Check the recovered installation offline against the same baseline
before starting its service. Never overlay an existing database or WAL.
The snapshot predates profile practice. If new answers exist, preserve those
workspaces and reconcile them before reverting.
