import json
import shlex
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from conftest import add_question
from test_family import Browser
from test_reports_generation import add_report_attempt

from satprep import config, household, profile_backup, profiles, reports, server
from satprep.db import db_context


@pytest.fixture
def parent(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(Path, "is_mount", lambda path: path == tmp_path)
    monkeypatch.delenv("SAT_REPORT_LLM", raising=False)
    browser = Browser(server.create_app(household=True))
    browser.visit("/setup", 303, pin="123456")
    manage = browser.login("parent", "123456")
    browser.visit(manage, 303, nickname="Secret", pin="444444")
    return browser, manage


def status():
    return json.loads((config.DATA_DIR / "household.json").read_text())


def seed(learner):
    (learner.root / "images/figure").write_text("private-marker")
    with db_context(learner.db_path) as conn:
        qid = add_question(conn, images=["figure"], correct="B", passage="private-marker")
        add_report_attempt(conn, qid)


def test_partial_failure_and_selective_retry(parent, tmp_path, monkeypatch, capsys):
    a = profiles.list_profiles()[0]
    seed(a)
    b = profiles.create_profile("Secret")
    c = profiles.create_profile("Secret")
    replica = tmp_path / "replica"
    replica.mkdir(mode=0o700)
    assert household.run("run", replica) == 0
    previous = status()
    image = a.root / "images/figure"
    image.unlink()
    copytree = shutil.copytree

    def interrupted(source, destination, *args, **kwargs):
        if Path(destination).is_relative_to(replica / b.profile_id):
            Path(destination).mkdir()
            raise OSError("private-marker")
        return copytree(source, destination, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copytree", interrupted)
        assert household.run("run", replica) == 1
    failed = status()
    old = previous[a.profile_id]["backup"]
    assert failed[a.profile_id]["backup"]["generation"] == old["generation"]
    assert (replica / a.profile_id / old["generation"] / a.profile_id / "images/figure").is_file()
    assert failed[b.profile_id]["transfer"]["result"] == "failure"
    assert len(list((replica / c.profile_id).iterdir())) == 2
    image.write_text("private-marker")
    monkeypatch.setattr(reports, "run_report_generation", lambda *_: pytest.fail("repeated report"))
    assert household.run("retry", replica) == 0
    assert household.run("retry", replica) == 0
    after = status()
    assert after[b.profile_id]["backup"] == failed[b.profile_id]["backup"]
    for learner in (a, b, c):
        assert len(list((replica / learner.profile_id).iterdir())) == 2
    for owner, job in [(a.profile_id, "backup"), (b.profile_id, "transfer")]:
        assert after[owner][job]["result"] == "success"
        assert after[owner][job]["failure"] == failed[owner][job]["failure"]
        assert after[owner][job]["success"]
    assert household.run("status", None) == 0
    output = capsys.readouterr()
    for secret in ("Secret", "private-marker", parent[0].cookie):
        assert secret not in output.out + output.err


def test_offsite_registry_recovery(parent, tmp_path, monkeypatch):
    browser, manage = parent
    a = profiles.list_profiles()[0]
    browser.visit(manage, 303, nickname="Other", pin="333333")
    b = next(p for p in profiles.list_profiles() if p != a)
    learner = Browser(browser.app)
    old = learner.login(a.profile_id, "444444")
    seed(a)
    seed(b)
    incomplete = config.DATA_DIR / "profiles" / ("a" * 32)
    incomplete.mkdir()
    replica = tmp_path / "replica"
    replica.mkdir(mode=0o700)
    assert household.run("run", replica) == 0
    assert incomplete.name not in status()
    report = next((a.root / "reports").glob("*.html"))
    expected = report.read_bytes()
    clean = tmp_path / "recovered"
    monkeypatch.setattr(config, "DATA_DIR", clean)
    store = shutil.copytree(replica, clean / "profile-backups")
    family, first, second = [
        next((store / owner).iterdir()) for owner in ("family", a.profile_id, b.profile_id)
    ]
    with closing(sqlite3.connect(family / "family.db")) as db:
        assert db.execute("SELECT count(*) FROM logins").fetchone() == (0,)
    with pytest.raises(profiles.ProfileError):
        profile_backup.restore_registry([first], family)
    image = second / b.profile_id / "images/figure"
    image.unlink()
    with pytest.raises(profiles.ProfileError):
        profile_backup.restore_registry([first, second], family)
    assert not (clean / "family.db").exists() and not (clean / "profiles").exists()
    image.write_text("private-marker")
    profile_backup.main(["restore-registry", str(family), str(first), str(second)])
    assert {p.profile_id for p in profiles.list_profiles()} == {a.profile_id, b.profile_id}
    restored = profiles.resolve_profile(a.profile_id)
    assert (restored.root / "reports" / report.name).read_bytes() == expected
    assert (restored.root / "images/figure").read_text() == "private-marker"
    browser.app = learner.app = server.create_app(household=True)
    browser.visit(manage, 403)
    learner.visit(old + "/", 403)
    browser.login("parent", "123456")
    learner.login(a.profile_id, "444444")
    peer = profiles.resolve_profile(b.profile_id)
    before = peer.db_path.read_bytes()
    (restored.root / "reports" / report.name).unlink()
    profile_backup.restore(a.profile_id, first)
    assert (restored.root / "reports" / report.name).read_bytes() == expected
    assert peer.db_path.read_bytes() == before
    with pytest.raises(profiles.ProfileError):
        profile_backup.restore_registry([first, second], family)


def test_install_upgrade_and_restart(parent, tmp_path):
    browser, manage = parent
    source = Path(__file__).resolve().parents[1]
    deploy = shutil.copytree(source / "deploy", tmp_path / "deploy")
    shutil.copytree(source / "satprep", tmp_path / "satprep")
    units = tmp_path / "units"
    units.mkdir()
    installer = deploy / "install.sh"
    installer.write_text(installer.read_text().replace("/etc/systemd/system", str(units)))
    tools = tmp_path / ".venv/bin"
    tools.mkdir(parents=True)
    launcher = tools / "python"
    launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    launcher.chmod(0o755)
    for name, body in {
        "id": 'case "$*" in "-u") echo 0;; "-gn worker") echo group;; *) echo 500;; esac',
        "sudo": "echo /opt/bin/uv",
        "install": "exit 0",
        "systemctl": 'echo "$*" >> operations',
    }.items():
        script = tools / name
        script.write_text("#!/bin/sh\n" + body)
        script.chmod(0o755)
    env = dict(
        PATH=f"{tools}:/usr/bin:/bin", SATPREP_SERVICE_USER="worker", SATPREP_BIND="", USER="worker"
    )
    for count in (1, 2):
        subprocess.run(["bash", installer, "--household"], cwd=tmp_path, env=env, check=True)
        serving = (units / "satprep.service").read_text()
        assert "Environment=SATPREP_FAMILY=1" in serving and "--host 127.0.0.1" in serving
        job = (units / "satprep-household.service").read_text()
        assert "User=worker" in job and "UMask=0077" in job
        command = next(
            line.removeprefix("ExecStart=")
            for line in job.splitlines()
            if line.startswith("ExecStart=")
        )
        subprocess.run(shlex.split(command), cwd=tmp_path, env=env, check=True)
        assert len(status()) == count + 1
        if count == 1:
            browser.visit(manage, 303, nickname="Secret", pin="333333")
    operations = (tmp_path / "operations").read_text()
    assert operations.count("restart satprep.service satprep-household.timer") == 2
    assert "disable --now satprep-backup.timer" in operations
    assert sorted(
        len(list(folder.iterdir())) for folder in (config.DATA_DIR / "profile-backups").iterdir()
    ) == [1, 2, 2]


def test_disconnected_volume_does_not_receive_local_copies(parent, tmp_path, monkeypatch):
    replica = tmp_path / "replica"
    replica.mkdir(mode=0o700)
    monkeypatch.setattr(Path, "is_mount", lambda path: False)
    assert household.run("run", replica) == 1
    assert not list(replica.iterdir())
    for jobs in status().values():
        assert jobs["backup"]["result"] == "success"
        assert jobs["transfer"]["result"] == "failure"


def test_retry_replicates_new_generation_after_interrupted_backup(parent, tmp_path, monkeypatch):
    owner = profiles.list_profiles()[0].profile_id
    replica = tmp_path / "replica"
    replica.mkdir(mode=0o700)
    assert household.run("run", replica) == 0
    previous = status()[owner]["backup"]["generation"]

    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(profile_backup, "backup", interrupt)
        with pytest.raises(KeyboardInterrupt):
            household.run("run", replica)
    assert household.run("retry", replica) == 0
    current = status()[owner]
    generation = current["backup"]["generation"]
    assert generation != previous
    assert current["transfer"]["generation"] == generation
    assert (replica / owner / generation / owner / "satprep.db").is_file()


def test_switch_to_local_keeps_transfer_history(parent, tmp_path):
    replica = tmp_path / "replica"
    replica.mkdir(mode=0o700)
    assert household.run("run", None) == 0
    saved = status()
    assert household.run("retry", replica) == 0
    prior = status()
    assert household.run("run", None) == 0
    assert household.run("retry", None) == 0
    for owner, jobs in status().items():
        assert prior[owner]["backup"] == saved[owner]["backup"]
        assert jobs["transfer"] == prior[owner]["transfer"]
        assert jobs["backup"]["generation"] != jobs["transfer"]["generation"]
        assert len(list((replica / owner).iterdir())) == 1


def test_retry_populates_replacement_volume_without_new_snapshots(parent, tmp_path):
    original, replacement = tmp_path / "original", tmp_path / "replacement"
    for volume in original, replacement:
        volume.mkdir(mode=0o700)
    assert household.run("run", original) == 0
    previous = status()
    assert household.run("retry", replacement) == 0
    for owner, jobs in status().items():
        assert jobs["backup"] == previous[owner]["backup"]
        generation = jobs["backup"]["generation"]
        assert profile_backup.replicated(owner, generation, replacement)
        assert profile_backup.replicated(owner, generation, original)
