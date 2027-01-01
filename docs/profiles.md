# Local learner workspaces

Creating a profile disables single-user commands in this checkout.
Read the [rollout checklist](rollout.md) before creating one.

```sh
id=$(satprep profile create "Example")
satprep profile list
satprep profile rename "$id" "Example Two"
satprep profile stats "$id"
satprep profile drill "$id" --count 3
```

Creation initializes an empty database. Drills require questions in that
database. Clean bank initialization is separate. Leave real learner data in
place until the rollout rehearsal passes.

The local registry consists of directories under `data/profiles/`. Each
registered directory contains a `nickname` file, `satprep.db` and private
`reports/`, `images/`, `imports/` and `exports/` directories. Nicknames may
repeat. Use the full ID printed by create or list. Renaming changes only the
nickname file. Keep the entire directory private.

There is no current learner setting. Profile IDs select local workspaces and
provide no authentication. Use the household server with a separate PIN for
each learner on a trusted network.
