# Private reports and reviews

Run `satprep profile list` and use the full ID. Set `id` to that value for
the examples below. Family mode (`SATPREP_FAMILY=1`) and installations
with registered profiles require exactly one explicit learner per invocation.

## Scheduled or manual reports

The [household timer](rollout.md#nightly-maintenance) discovers learners automatically.
For manual scheduling run one job per learner from the installed environment. Pass a fixed full ID
as a separate argument in each job. Both entry points use the same database
lease, checkpoint and private reports directory as the web UI.

```sh
python -m satprep.reports --profile "$id"
# Equivalent script entry point
python scripts/gen_error_report.py --profile "$id"
```

Omit `--out` for scheduled runs. For a single run, `--out weekly.html`
selects an unused filename under that profile's `reports/`. A completed name
cannot be reused by the same learner. A busy generator or no pending work
returns success with a status message. A failed generation exits nonzero.
Retry the same command. Only successful scans advance the checkpoint.

## Review a miss

Use the learner's own question and review IDs. These examples assume
question 7 and a generated review ID of 3.

```sh
satprep review --profile "$id" generate --question-id 7
satprep review --profile "$id" show --id 3
satprep review --profile "$id" approve --id 3
satprep review --profile "$id" edit --id 3 --exact-failure "Check the qualifier"
satprep review --profile "$id" export --id 3
satprep explain --profile "$id" --question-id 7
python -m satprep.reports --profile "$id"
```

Inspect the draft before approving. Keep interactive output, especially
`show`, `explain` and deletion records, out of job logs. Export writes
`exports/review-q7.md` inside the profile. Re-export to update that copy.
Coaching reads approved or edited reviews directly from the learner's
database when the active question, fingerprint and chosen answer match.
It skips the shared knowledge index. Approval, edits and withdrawal of
approval queue a scan from the earliest matching nonhistorical miss.
The next generation writes a new report and preserves previous snapshots.

Reports and profile coaching use local rules by default. Setting
`SAT_REPORT_LLM=1` with configured explanation credentials allows the
configured endpoint to receive private evidence for model explanations.
Leave it unset for local-only operation.
