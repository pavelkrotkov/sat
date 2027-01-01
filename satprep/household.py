"""Nightly reports, backups and optional replication for the serving host."""

import argparse
import fcntl
import json
import os
import re
from pathlib import Path

from . import config, profile_backup, profiles, reports
from .clock import utc_now
from .db import db_context


def _report(owner: str) -> None:
    workspace = profiles.maintenance_target(owner)
    with db_context(workspace.db_path) as conn:
        result = reports.run_report_generation(conn)
    if result.status not in (reports.COMPLETED, reports.NO_OP):
        raise RuntimeError("Report incomplete.")


def _record(path: Path, state: dict, owner: str, job: str, result: str) -> None:
    record = state[owner].setdefault(job, {})
    record["result"] = result
    record[result] = utc_now()
    temporary = path.with_suffix(".new")
    temporary.write_text(json.dumps(state))
    temporary.replace(path)


def _execute(owner: str, job: str, jobs: dict, owners: set[str], replica: Path | None) -> None:
    if job == "report":
        _report(owner)
    elif job == "backup":
        saved = (
            profile_backup.backup_family(owners)
            if owner == "family"
            else profile_backup.backup(owner)
        )
        jobs[job]["generation"] = saved.name
    else:
        if not replica or jobs["backup"]["result"] != "success":
            raise RuntimeError("No target or current generation.")
        profile_backup.transfer(owner, jobs["backup"]["generation"], replica)


def _run_owner(
    owner: str, owners: set[str], state: dict, path: Path, retry: bool, replica: Path | None
) -> bool:
    jobs = state.setdefault(owner, {})
    failed = False
    work = ["backup"] if owner == "family" else ["report", "backup"]
    if replica or "transfer" in jobs:
        work.append("transfer")
    for job in work:
        record = jobs.get(job, {})
        if retry and record.get("result") not in ("failure", "running"):
            continue
        _record(path, state, owner, job, "running")
        try:
            _execute(owner, job, jobs, owners, replica)
        except Exception:
            # Exceptions can contain private content. Persist only job outcomes.
            _record(path, state, owner, job, "failure")
            failed = True
        else:
            _record(path, state, owner, job, "success")
    return not failed


def run(action: str, replica: Path | None) -> int:
    registry = config.DATA_DIR / "profiles"
    if registry.is_symlink():
        raise ValueError("Linked registry.")
    status = config.DATA_DIR / "household.json"
    with (config.DATA_DIR / "household.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(status.read_text()) if status.exists() else {}
        if action == "status":
            print(json.dumps(state, indent=2, sort_keys=True))
            return 0
        owners = {p.name for p in registry.iterdir() if re.fullmatch("[0-9a-f]{32}", p.name)}
        if not owners:
            raise ValueError("No registered learners.")
        failed = 0
        for owner in sorted(owners | state.keys() | {"family"}):
            if not _run_owner(owner, owners, state, status, action == "retry", replica):
                failed += 1
        print(f"Owners with failed jobs: {failed}")
        return int(bool(failed))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "retry", "status"))
    parser.add_argument("--replica", type=Path, help="existing private off-host directory")
    args = parser.parse_args()
    os.umask(0o077)
    os.environ.pop("SAT_REPORT_LLM", None)
    try:
        return run(args.action, args.replica)
    except (OSError, ValueError):
        parser.error("Check registry, job lock and private status file.")


if __name__ == "__main__":
    raise SystemExit(main())
