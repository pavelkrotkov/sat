# SAT R&W Trainer (`satprep`)

Local-first SAT Reading & Writing training software. This repository is intended
to contain **source code only**: it does not redistribute SAT questions, answer
keys, student history, scraped review pages, or a question database.

SAT and College Board are trademarks of their respective owner. This project is
independent and unaffiliated; those names are used only to describe compatible
workflows and source material that a user may choose to supply locally.

## Data stays local

Question text, answer data, attempts, scores, generated reports, imports,
exports, browser state, backups, and other runtime material belong on the user's
machine and are gitignored. See [`docs/data-boundary.md`](docs/data-boundary.md)
for the exact public/private boundary and publication checks.

The main local paths are:

```text
data/          SQLite runtime state
imports/       user-supplied permitted imports
outputs/       scraper/export output
artifacts/     HTML/image/debug snapshots
exports/       corpus snapshots
backups/       database backups
kb/            local/private knowledge and review material
```

Do not commit those directories or generated question files elsewhere in the
tree. Pre-commit and CI run `scripts/check_public_repo.py` to enforce that rule.

## Install and run

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run satprep ingest
uv run satprep analyze
uv run satprep serve
```

The web UI binds to `127.0.0.1:8765` by default. It has no authentication; use
`--host 0.0.0.0` only on a network you trust. Generic systemd deployment and
backup templates are in [`deploy/`](deploy/README.md).

CLI commands include `ingest`, `analyze`, `drill`, `benchmark`, `stats`,
`serve`, `fetch-qbank`, `explain`, `review`, and `remediate`.

Wrong-answer reports use local rules by default, even when an LLM API key is
configured. Set `SAT_REPORT_LLM=1` in the server or report CLI environment to
enable LLM explanations in reports using the existing explanation credentials
and model settings.

## Household rehearsal

Follow the [trusted-network rollout checklist](docs/rollout.md) before cutover.
Family access is off by default. For a synthetic rehearsal, run
`SATPREP_FAMILY=1 uv run satprep serve` and open `http://127.0.0.1:8765/`
on the host to set the first parent PIN. Sign in as Parent to add a learner,
rename one or set a new PIN. A workspace created from the CLI needs a PIN
before it appears in the picker. New workspaces start empty.

Use separate browser profiles or devices for simultaneous learners. Open
History to resume a drill. Use **Sign out & switch** before sharing a browser.
Logins expire after four hours. Five failed attempts block that profile for
five minutes. A parent PIN reset for a learner revokes all that learner’s logins.
Keep `data/family.db` and `data/access/` private and outside learner backups.

Only use a trusted network. Plain HTTP does not encrypt PINs or cookies.
Household reports and figures use the signed-in learner’s private folders.
Coaching skips the shared knowledge index because it may contain personal reviews.
Family mode excludes benchmarks and legacy admin tools.
Keep the opt-in flag off for normal use until rollout checks pass.

## Foundation practice

Choose **Start Drill → Foundation practice** for up to eight untimed questions
with feedback after each answer. Other modes remain available. Each new set
uses the latest completed answer per question, looking at the six most recent
distinct questions of known difficulty in each official domain. Imports, benchmarks and
unfinished drills do not establish readiness. Resuming keeps the original set.

- With fewer than six, stay with the usual easy/medium mix.
- Five or more correct at confidence 3, including at least two medium or hard,
  allow up to two hard questions from qualifying domains. Guesses never count
  toward this threshold.
- Two or more misses in six prioritize up to two additional questions from
  those domains, easy first. When domains differ, the suggestion favors support.
- Up to two due easy/medium reviews get first priority, oldest due first.
  Remaining places favor less-seen easy and medium questions. Unknown
  difficulty only fills shortages. No permanent level is assigned.

## Supplying your own permitted data

The application supports local inputs without requiring them to be checked into
Git:

- place supported CSV/JSON imports in `imports/`;
- run the optional local Playwright scraper to populate `outputs/` and
  `artifacts/` from an account you are authorized to use;
- use `satprep fetch-qbank` where access to the upstream source and downstream
  use are permitted.

Users are responsible for having the right to access and use any question or
answer material they supply. The repository license covers the code, not
third-party test content.

### Verifying Question Bank imports

Use `uv run --extra bank satprep fetch-qbank` for live imports, and include
`--extra bank` on the existing import or bank-build command for local files.
The serving app needs no graphics tools. Importing charts uses Pillow and
resvg with [Crimson Text](satprep/fonts/OFL.txt), bundled under the SIL OFL.

Keep inline tables and charts in the source HTML. The importer checks visible
table values and spans, renders supported SVG and embedded images locally,
and checks the saved pixels. It rejects unsupported figures, blank images,
and prompts requiring a missing visual. Check invalid counts after each
batch. A household bank build fails before publication if validation fails.
Use original source material to correct the rejected record before retrying.
These checks cannot tell whether a chart supplied by an author is factually
correct. New bank packages include visual content in question identity so
two otherwise identical questions can have different data.

## Architecture

```text
local sources                    local generated state
-----------------------------    -----------------------------
outputs/ + artifacts/  ------->  data/satprep.db
imports/               ------->  questions, attempts, tags,
                                 weaknesses, sessions, traces
```

Source modules are split between `satprep/corpus/` (question ingestion,
fingerprints, archives and tags), `satprep/training/` (selection, sessions,
spacing and weakness modelling), and the top-level application/CLI/server
modules. Runtime data is not needed to build or test the package.

## Optional Bluebook scraper

`scrape_wrong_questions.py` is a local Playwright scraper for College Board My
Practice. It pauses for user login, visits review pages, and writes generated
material only to ignored local directories. `export_md_to_pdf.sh` can render a
local Markdown report with Pandoc/Chromium.

No scraper output or browser profile belongs in this repository.

## Development

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run ty check --extra-search-path . .
python scripts/check_public_repo.py
```

Pre-commit runs formatting/lint checks plus the public-repository leak guard.
CI also runs Gitleaks as a dedicated secret scan.

## License

The project code is licensed under the [MIT License](LICENSE). Third-party SAT
questions, explanations, exports, transcripts, and other content are not part
of this distribution and are not licensed by this repository.
