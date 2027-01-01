"""Opt-in household access. Credentials and logins stay outside learner backups."""

import hashlib
import re
import secrets
import sqlite3
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from html.entities import name2codepoint
from pathlib import Path
from time import time

from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response

from . import activity, config, profiles, reports
from .db import db_context

LIFETIME = 4 * 3600
COOKIE = "satprep_login"
router = APIRouter()


@contextmanager
def _store():
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(config.DATA_DIR / "family.db")) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS accounts(
            owner TEXT PRIMARY KEY, salt BLOB, verifier BLOB,
            failures INTEGER DEFAULT 0, blocked_until REAL DEFAULT 0)""")
        db.execute("""CREATE TABLE IF NOT EXISTS logins(
            token TEXT PRIMARY KEY, owner TEXT, scope TEXT, generation TEXT, expires REAL)""")
        yield db


def _generation(owner, *, issue=False):
    # Offline restore unlinks this marker. A later login must never revive old cookies.
    path = config.DATA_DIR / "access" / owner
    if path.is_file():
        return path.read_text()
    if issue:
        path.parent.mkdir(exist_ok=True)
        path.write_text(secrets.token_hex(16))
        return path.read_text()
    return None


def _derive(pin, salt):
    return hashlib.scrypt(pin.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024 * 1024)


def _validate(pin):
    if not re.fullmatch("[0-9]{6,12}", pin):
        raise HTTPException(400, "Use 6–12 digits.")


def _set_pin(db, owner, pin):
    salt = secrets.token_bytes(16)
    db.execute("DELETE FROM logins WHERE owner=?", (owner,))
    db.execute(
        "INSERT OR REPLACE INTO accounts(owner,salt,verifier) VALUES(?,?,?)",
        (owner, salt, _derive(pin, salt)),
    )


def _verify(db, owner, pin):
    row = db.execute("SELECT * FROM accounts WHERE owner=?", (owner,)).fetchone()
    if not row:
        return False
    if row["blocked_until"] > time():
        raise HTTPException(429, "Too many attempts. Try again in five minutes.")
    success = secrets.compare_digest(row["verifier"], _derive(pin, row["salt"]))
    failures = 0 if success else row["failures"] + 1
    db.execute(
        "UPDATE accounts SET failures=?, blocked_until=? WHERE owner=?",
        (failures % 5, time() + 300 if failures == 5 else 0, owner),
    )
    return success


def _local(request):
    return (
        request.client
        and request.client.host in ("127.0.0.1", "::1")
        and request.url.hostname in ("127.0.0.1", "::1", "localhost")
    )


def _token(request):
    return hashlib.sha256(request.cookies.get(COOKIE, "").encode()).hexdigest()


def _active(db, request):
    row = db.execute(
        "SELECT * FROM logins WHERE token=? AND expires>?", (_token(request), time())
    ).fetchone()
    if row and row["generation"] == _generation(row["owner"]):
        return row
    return None


def profile_labels() -> dict[str, str]:
    names = {}
    for workspace in profiles.list_profiles():
        try:
            names[workspace.profile_id] = workspace.nickname
        except (OSError, UnicodeError):
            names[workspace.profile_id] = "Learner"
    counts = Counter(names.values())
    parent_labels = {"Parent", "Parent · manage learners"}
    reserved = set(names.values())
    labels = {}
    for owner, name in names.items():
        label = name
        if counts[name] > 1 or name in parent_labels:
            index = 1
            while f"{name} ({index})" in reserved:
                index += 1
            label = f"{name} ({index})"
            reserved.add(label)
        labels[owner] = label
    return labels


@router.get("/")
def picker(request: Request):
    with _store() as db:
        enrolled = {row["owner"] for row in db.execute("SELECT owner FROM accounts")}
        learners = {p.profile_id: p for p in profiles.list_profiles() if p.profile_id in enrolled}
        active = _active(db, request)
    if active and active["owner"] == "parent":
        request.state.scope = active["scope"]
    elif active and active["owner"] in learners:
        request.state.scope = active["scope"]
        request.state.workspace = learners[active["owner"]]
        request.state.prefix = f"/practice/{active['scope']}"
    return request.app.state.templates.TemplateResponse(
        request,
        "family.html",
        {"ready": "parent" in enrolled, "local": _local(request), "learners": learners.values()},
    )


@router.post("/setup")
def setup(request: Request, pin: str = Form(...)):
    if not _local(request):
        raise HTTPException(403)
    _validate(pin)
    with _store() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM accounts WHERE owner='parent'").fetchone():
            raise HTTPException(409, "Parent already configured.")
        _set_pin(db, "parent", pin)
    return RedirectResponse("/", 303)


@router.post("/login")
def login(request: Request, owner: str = Form(...), pin: str = Form(...)):
    _validate(pin)
    secret = secrets.token_urlsafe()
    scope = secrets.token_hex(16)
    with _store() as db:
        # Serialize the attempt counter across browsers, including failed logins.
        db.execute("BEGIN IMMEDIATE")
        success = _verify(db, owner, pin)
        if success:
            db.execute("DELETE FROM logins WHERE token=? OR expires<=?", (_token(request), time()))
            db.execute(
                "INSERT INTO logins VALUES(?,?,?,?,?)",
                (
                    hashlib.sha256(secret.encode()).hexdigest(),
                    owner,
                    scope,
                    _generation(owner, issue=True),
                    time() + LIFETIME,
                ),
            )
    if not success:
        raise HTTPException(403, "Check the profile and PIN.")
    destination = f"/parent/{scope}" if owner == "parent" else f"/practice/{scope}/"
    response = RedirectResponse(destination, 303)
    response.set_cookie(
        COOKIE,
        secret,
        max_age=LIFETIME,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return response


@router.post("/logout/{scope}")
def logout(request: Request, scope: str):
    with _store() as db:
        deleted = db.execute(
            "DELETE FROM logins WHERE token=? AND scope=?", (_token(request), scope)
        )
        if not deleted.rowcount:
            raise HTTPException(403)
    response = RedirectResponse("/", 303)
    response.delete_cookie(COOKIE)
    return response


def _authorize(request, scope, *, parent):
    with _store() as db:
        row = _active(db, request)
    if not row or row["scope"] != scope or (row["owner"] == "parent") != parent:
        raise HTTPException(403, "Return to / and sign in again.")
    request.state.scope = scope
    return row["owner"]


def _student(request: Request, scope: str):
    owner = _authorize(request, scope, parent=False)
    request.state.workspace = profiles.resolve_profile(owner)
    request.state.prefix = f"/practice/{scope}"


def learner_conn(request: Request):
    with db_context(request.state.workspace.db_path) as conn:
        if profiles.database_owner(conn) != request.state.workspace.profile_id:
            raise HTTPException(403, "Profile unavailable.")
        yield conn


def figure_path(workspace, name):
    directory = workspace.root / "images"
    path = directory / name
    if (
        Path(name).name != name
        or "\\" in name
        or path.suffix.lower() not in {".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp"}
        or directory.is_symlink()
        or path.is_symlink()
        or not path.is_file()
        or path.stat().st_nlink != 1
    ):
        return None
    return path


@router.get(
    "/practice/{scope}/figures/{name}", dependencies=[Depends(_student), Depends(learner_conn)]
)
def private_figure(request: Request, name: str):
    path = figure_path(request.state.workspace, name)
    if path is None:
        raise HTTPException(404)
    headers = {
        "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
        "X-Content-Type-Options": "nosniff",
    }
    if path.suffix.lower() == ".svg":
        return Response(_svg_bytes(path), media_type="image/svg+xml", headers=headers)
    return FileResponse(path, headers=headers)


def _svg_bytes(path: Path) -> bytes:
    """Legacy HTML exports may repeat the SVG namespace and use HTML-only entities."""
    raw = path.read_bytes()
    namespace = b' xmlns="http://www.w3.org/2000/svg"'
    prefix, root, body = raw.partition(b"<svg ")
    start, sep, rest = body.partition(b">")
    duplicates = (root + start).count(namespace) - 1
    if root and duplicates > 0:
        raw = prefix + (root + start).replace(namespace, b"", duplicates) + sep + rest

    def numeric(match):
        if match[1] is None:
            return match[0]
        name = match[1].decode("ascii")
        if name in {"amp", "lt", "gt", "quot", "apos"} or name not in name2codepoint:
            return match[0]
        return f"&#{name2codepoint[name]};".encode("ascii")

    return re.sub(
        rb"<!\[CDATA\[.*?\]\]>|<!--.*?-->|&([A-Za-z][A-Za-z0-9]+);", numeric, raw, flags=re.S
    )


@router.get("/parent/{scope}")
def parent(request: Request, scope: str):
    _authorize(request, scope, parent=True)
    return request.app.state.templates.TemplateResponse(
        request, "family.html", {"parent": True, "learners": profiles.list_profiles()}
    )


@router.get("/parent/{scope}/overview")
def parent_overview(request: Request, scope: str):
    _authorize(request, scope, parent=True)
    return request.app.state.templates.TemplateResponse(
        request, "overview.html", activity.overview()
    )


@contextmanager
def _parent_snapshot(request, scope, profile_id):
    _authorize(request, scope, parent=True)
    with ExitStack() as stack:
        try:
            snapshot = stack.enter_context(activity.snapshot(profile_id))
        except (profiles.ProfileError, OSError, sqlite3.DatabaseError) as exc:
            raise HTTPException(404, "Profile unavailable.") from exc
        yield snapshot


@router.get("/parent/{scope}/overview/{profile_id}")
def parent_detail(request: Request, scope: str, profile_id: str):
    with _parent_snapshot(request, scope, profile_id) as (profile, db):
        return request.app.state.templates.TemplateResponse(
            request, "parent_detail.html", activity.detail(profile, db)
        )


@router.get("/parent/{scope}/overview/{profile_id}/reports/{name}")
def parent_report(request: Request, scope: str, profile_id: str, name: str):
    with _parent_snapshot(request, scope, profile_id) as (_, db):
        return report_response(db, name)


def report_response(conn, name):
    path = reports.completed_report_path(conn, name)
    if path is None:
        raise HTTPException(status_code=404)
    return FileResponse(
        path,
        media_type="text/html",
        headers={
            "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'"
        },
    )


@router.post("/parent/{scope}")
def manage(
    request: Request,
    scope: str,
    nickname: str = Form(...),
    profile_id: str = Form(""),
    pin: str = Form(""),
):
    _authorize(request, scope, parent=True)
    if pin or not profile_id:
        _validate(pin)
    with _store() as db:
        # Readers must clear before publication, not during the final commit.
        db.execute("BEGIN EXCLUSIVE")
        change = (
            profiles.resolve_profile(profile_id).stage_rename(nickname)
            if profile_id
            else profiles.stage_profile(nickname)
        )
        with change as learner:
            if pin:
                _set_pin(db, learner.profile_id, pin)
            db.commit()
    return RedirectResponse(f"/parent/{scope}", 303)


async def _protect(request: Request, call_next):
    if request.method == "POST" and request.headers.get("origin") != str(request.base_url).rstrip(
        "/"
    ):
        return PlainTextResponse("Use the household forms on this server.", status_code=403)
    response = await call_next(request)
    if hasattr(request.state, "prefix") and response.status_code == 303:
        response.headers["location"] = request.state.prefix + response.headers["location"]
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


def create_app(practice: APIRouter, templates):
    app = FastAPI(openapi_url=None)
    app.state.templates = templates
    app.middleware("http")(_protect)
    app.include_router(router)
    app.include_router(practice, prefix="/practice/{scope}", dependencies=[Depends(_student)])

    @app.exception_handler(sqlite3.OperationalError)
    async def busy(request, exc):
        if getattr(exc, "sqlite_errorcode", None) not in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise exc
        return PlainTextResponse("Storage is busy. Please try again.", status_code=503)

    @app.exception_handler(profiles.ProfileError)
    async def unavailable(request, exc):
        return PlainTextResponse(str(exc), status_code=400)

    return app
