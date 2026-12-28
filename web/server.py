"""Web backend for the audiobook pipeline -- Phase 1 (stages 1-4: ingest,
chapters, characters, scene chunking), plus stage 5a (voice enrichment,
pulled forward), plus real-usage-feedback fixes (progress, resumability,
cancellation, resource monitoring). See PROJECT_PLAN.md and the approved
plans for scope/decisions. Calls the same lib/ functions main.py's CLI
uses, directly, bypassing main.py's interactive input() prompts entirely
rather than modifying main.py -- this is a parallel entry point, not a
replacement.

Run with: uvicorn server:app --reload --app-dir web --port 8000
"""
import asyncio
import difflib
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
import tomllib
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from html import escape as html_escape
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import access
import archive
import audio_backend
import audio_mastering
import breeze_casting
import breeze_extend
import breeze_tts
import audio_setup
import cards
import cast_proposals
import narrator_analysis
import audio_qc
import chapters
import character_modeling
import code_version
import characters_store
import config
import crawler
import emotion_conversion
import endpoints
import export
import errlog
import fileio
import generic_cast
import generic_pool
import jobs
import llm
import llm_setup
import migration
import narration
import noise_qc
import pacing
import projects
import qc
import resource_monitor
import scene_chunking
import script_enhancement
import seed_registry
import series_migration
import stranded_audio
import seed_vc
import speaker_matching
import speaker_resolution
import text_hygiene
import tts
import tts_mounts
import undo
import undo_steps
import voice_gain
import workers
import worker_setup
import vault
import vault as vault_lib   # where a function's own `vault` names a path
import vocal_events
import voice_enrichment
import voice_packs
import voice_paths
import watermark
import voice_generation
from formater import DocumentConverter

# Taken at import, before anything can have edited a source file. Python loads
# a module once, so an edit that lands afterwards is invisible to this process
# -- and to the user, who has no way to tell that the file they just watched
# change is not the file executing. See lib/code_version.py; reported on
# /api/status as `code_stale` rather than acted on, because auto-reloading
# would kill the long-running jobs this exists to protect.
_SOURCE_ROOTS = [Path(__file__).resolve().parent.parent / "lib",
                 Path(__file__).resolve().parent]
_SOURCE_SNAPSHOT = code_version.snapshot(_SOURCE_ROOTS)

# The desktop app's container (ai-tts/compose.studio.yaml) sets this: there
# the app starts this server and nothing else, and the server brings up the
# model servers the loaded project's setup asks for -- the same rebind a
# project load does, so links, setups and mounts cannot disagree. In the
# background, under the switch lock: /api/identity reports it as `busy`
# meanwhile, and the desktop app waits for it before showing the interface.
START_MODEL_SERVERS = os.environ.get("AUDIOBOOK_START_MODEL_SERVERS") == "1"
_stack_error = None       # the model servers could not be started
_stack_warning = None     # they started, but not as the project's setup asked


def _start_model_servers():
    global _stack_error
    active = projects.active_project()
    if active is None:
        return
    global _stack_warning
    try:
        with jobs.exclusive("start the model servers"):
            switched = _switch_project(active)
        bound = tts_mounts.verify_bound(active)
        problems = [switched.get("note"), bound.get("detail") if bound.get("bound") is False else None]
        _stack_warning = " ".join(p for p in problems if p) or None
    except Exception as e:      # HTTPException from the switch, or a job somehow running
        _stack_error = f"Could not start the model servers for {active.name}: {getattr(e, 'detail', None) or e}"
        logging.getLogger("uvicorn.error").error(_stack_error)


@asynccontextmanager
async def _lifespan(_app):
    undo.clear()                     # finishes one a crash cut short; the rest is from the last session
    if START_MODEL_SERVERS:
        threading.Thread(target=_start_model_servers, name="start-model-servers", daemon=True).start()
    yield
    undo.clear()


app = FastAPI(title="AudioHearth backend", lifespan=_lifespan)


@app.exception_handler(config.NoBookError)
async def _no_book(request: Request, exc: config.NoBookError):
    """A book endpoint asked with nothing loaded -- a fresh install, before its
    first project. It answered with a 500 and a traceback (#33)."""
    return JSONResponse({"detail": str(exc)}, status_code=400)

STATIC_DIR = Path(__file__).resolve().parent / "static"
# The classic UI: a developer option, never served unless asked for (see index_classic).
CLASSIC_DIR = Path(__file__).resolve().parent / "classic"
CLASSIC_UI = os.environ.get("AUDIOBOOK_CLASSIC_UI") == "1" and (CLASSIC_DIR / "index.html").is_file()

# Visitor log -- separate from uvicorn's access log, which records
# cloudflared's address (127.0.0.1) for every tunnelled visitor alike and so
# can't answer "who is hitting this". Warnings always reach the console;
# the full per-request stream is written only when AUDIOBOOK_ACCESS_LOG is
# set, so a local run gains nothing to read and nothing to rotate.
_visitor_log = logging.getLogger("audiobook.visitors")
_visitor_log.setLevel(logging.INFO)
_visitor_log.propagate = False  # the file is its own stream, not console noise
if access.ACCESS_LOG_PATH:
    _visitor_handler = logging.handlers.RotatingFileHandler(
        access.ACCESS_LOG_PATH, maxBytes=10_000_000, backupCount=5, encoding="utf-8")
    _visitor_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    _visitor_log.addHandler(_visitor_handler)


@app.middleware("http")
async def _gate_request(request: Request, call_next):
    """Authentication, then read-only enforcement, in that order.

    Both live in one middleware so the order is visible rather than implied
    by registration order: an unauthenticated request must not learn what
    read-only mode would have said.

    Two ways in, either sufficient, both no-ops when unset (the local
    default): a shared password over HTTP Basic, or a secret link carrying
    ?k=<token>. The link exists because the people this gets shared with are
    non-technical, and every login prompt -- Cloudflare's email + one-time
    PIN, or a browser password dialog -- is somewhere they can bounce off.
    See access.py for why Cloudflare Access can't cover that case.

    Middleware rather than a router-wide dependency on purpose: this has to
    hold for every route including ones added later, and a dependency list
    is something a new endpoint can forget to join. Read-only is keyed on
    the HTTP verb, minus a short explicit exemption list for the POSTs that
    only read -- again, access.py.
    """
    started = time.monotonic()
    # Failed logins are throttled per client (#36, access.py): a locked-out
    # client is refused before its credentials are even looked at. Only a
    # request that PRESENTS a credential is a guess: the desktop app's probe
    # and a browser's first request carry none, and a 429 there would read as
    # "another program holds the port".
    credentials = (request.headers.get("authorization"), request.cookies.get(access.LINK_COOKIE),
                   request.query_params.get(access.LINK_PARAM))
    client = access.client_key(request.headers, request.client.host if request.client else None)
    presented = any(credentials)
    locked = presented and access.locked_out(client)
    verdict = access.AUTH_DENY if locked else access.authenticate(*credentials)
    if presented and not locked and verdict == access.AUTH_DENY:
        access.record_failure(client)
        await asyncio.sleep(access.DENY_DELAY_S)       # async: other requests are not held up
    elif verdict in (access.AUTH_OK, access.AUTH_NEW_LINK):
        access.clear_failures(client)

    if locked:
        response = JSONResponse({"detail": "Too many failed attempts -- try again later."}, status_code=429,
                                headers={"Retry-After": str(access.retry_after(client))})
    elif verdict == access.AUTH_DENY:
        response = _unauthenticated_response()
    elif access.blocks(request.method, request.url.path):
        response = JSONResponse({"detail": access.READ_ONLY_MESSAGE}, status_code=403)
    elif access.cross_origin_blocked(request.method, request.headers.get("origin"), _ALLOWED_ORIGIN_PORT):
        response = JSONResponse({"detail": "Cross-origin request blocked."}, status_code=403)
    # Only a navigation can be redirected: bouncing a POST through a 303
    # would turn it into a GET and drop its body. Anything else carrying a
    # valid token is served normally and just collects the cookie on the way
    # out, so it never has to send the token twice.
    elif verdict == access.AUTH_NEW_LINK and request.method in ("GET", "HEAD"):
        response = _accept_link_token(request)
    else:
        response = await undo_steps.run(app, request, call_next)
        if access.READ_ONLY:
            response = await _without_host_paths(response)
        if verdict == access.AUTH_NEW_LINK:
            _set_link_cookie(response, request)

    for header, value in access.SECURITY_HEADERS.items():
        response.headers.setdefault(header, value)
    _log_visitor(request, response, verdict, time.monotonic() - started)
    return response


def _log_visitor(request: Request, response, verdict: str, elapsed: float) -> None:
    """One line per request naming the real client.

    A rejection is always logged, at WARNING, even with no access log
    configured -- a burst of them on a shared instance is the one thing you
    would want to notice without having opted in first. Everything else goes
    to AUDIOBOOK_ACCESS_LOG only, so a local run stays as quiet as before.

    /api/status and /api/identity are excluded for the same reason they are
    excluded from uvicorn's access log: every open tab polls the first, the
    desktop app's watchdog the second, every 3s, and they would bury the rest.
    """
    who = access.client_description(request.headers, request.client.host if request.client else None)

    if verdict == access.AUTH_DENY:
        # Console via uvicorn's own logger so it shows up wherever the server
        # output is being watched, file as well when one is configured.
        logging.getLogger("uvicorn.error").warning("DENIED %s %s %s", who, request.method, request.url.path)
        if access.ACCESS_LOG_PATH:
            _visitor_log.warning("DENIED %s %s %s", who, request.method, request.url.path)
        return

    if access.ACCESS_LOG_PATH is None or request.url.path in ("/api/status", "/api/identity"):
        return
    _visitor_log.info("%s %s %s -> %s (%.0fms)", who, request.method, request.url.path,
                      response.status_code, elapsed * 1000)


async def _without_host_paths(response):
    """A JSON response with every absolute host path cut to its last component
    (read-only mode, #35; access.redact_paths). Anything else -- audio, pages,
    an event stream -- passes untouched."""
    if not response.headers.get("content-type", "").startswith("application/json"):
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    try:
        content = json.dumps(access.redact_paths(json.loads(body)), ensure_ascii=False).encode("utf-8")
    except (ValueError, UnicodeDecodeError):
        content = body
    redacted = Response(content=content, status_code=response.status_code)
    redacted.raw_headers = [(k, v) for k, v in response.raw_headers if k.lower() != b"content-length"] \
        + [(b"content-length", str(len(content)).encode())]
    return redacted


def _unauthenticated_response():
    """401 with a Basic challenge when there's a password to type, otherwise
    a plain 403 page -- in link-token mode a browser prompt is unanswerable,
    so it would just look broken. The page deliberately says nothing about
    what this instance is beyond "you need the full link"."""
    if access.deny_with_prompt():
        return JSONResponse(
            {"detail": "Authentication required."},
            status_code=401,
            headers={"WWW-Authenticate": access.BASIC_REALM},
        )
    return HTMLResponse(
        "<title>AudioHearth</title>"
        "<div style='font:16px/1.5 system-ui;max-width:34em;margin:16vh auto;padding:0 1.5em'>"
        "<h1 style='font-size:20px'>This link is incomplete</h1>"
        "<p>Open the full link you were sent -- it ends in a long access key. "
        "Copying only part of it, or the address from the bar after it was trimmed, "
        "lands here.</p></div>",
        status_code=403,
    )


def _accept_link_token(request: Request):
    """Exchange a valid ?k=<token> for a cookie, then redirect to the same
    URL without it.

    The redirect is the point: the token stops showing in the address bar,
    in screenshots, and in anything the visitor copies out of it, while the
    cookie keeps audio and SSE working without the query param being on
    every request. 303 so the follow-up is always a GET. Other query params
    are preserved -- dropping them would break any link that carries both.
    """
    kept = [(k, v) for k, v in request.query_params.multi_items() if k != access.LINK_PARAM]
    target = request.url.path + ("?" + urlencode(kept) if kept else "")
    response = RedirectResponse(target, status_code=303)
    _set_link_cookie(response, request)
    return response


def _set_link_cookie(response, request: Request) -> None:
    """Secure only when the request actually arrived over TLS -- cloudflared
    forwards plain http to us and says so in X-Forwarded-Proto, so trusting
    request.url.scheme alone would never set Secure behind the tunnel, while
    setting it unconditionally would silently drop the cookie for anyone
    testing over http on the LAN."""
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    is_https = forwarded == "https" or request.url.scheme == "https"
    response.set_cookie(
        access.LINK_COOKIE, access.LINK_TOKEN,
        max_age=access.LINK_COOKIE_MAX_AGE,
        httponly=True,       # no reason for JS to read it; keeps it out of XSS reach
        samesite="lax",      # the link is followed from chat/email, so strict would drop it
        secure=is_https,
        path="/",
    )


if access.READ_ONLY:
    logging.getLogger("uvicorn.error").warning("READ-ONLY MODE: state-changing requests will be rejected with 403.")
if access.PASSWORD:
    logging.getLogger("uvicorn.error").warning(
        "Password protection ON (user %r). Basic Auth sends the password reversibly "
        "encoded -- serve this over HTTPS only.", access.USERNAME)
if access.LINK_TOKEN:
    logging.getLogger("uvicorn.error").warning(
        "Secret-link access ON. Share: https://<public host>/?%s=<the token> "
        "-- anyone holding that link is in, so treat it as the credential it is.",
        access.LINK_PARAM)
if access.PUBLIC_HOST:
    logging.getLogger("uvicorn.error").warning(
        "Public host configured as %s -- make sure Cloudflare Access (or equivalent) "
        "sits in front of it; this app has no authentication of its own.", access.PUBLIC_HOST)


class _QuietPollingFilter(logging.Filter):
    """Uvicorn's access log otherwise logs every /api/status poll (every
    ~3s per open browser tab, for the resource-monitor panel) at the same
    level as everything else -- found live this drowns out real pipeline
    output in the same terminal. The desktop app's /api/identity watchdog
    polls at the same rate. Everything else still logs normally.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return "/api/status" not in message and "/api/identity" not in message


logging.getLogger("uvicorn.access").addFilter(_QuietPollingFilter())

# The qwen3-tts + seed-vc containers -- both under ai-tts's own compose
# project, separate from ai-stack's LLM. seed-vc is profile-gated
# (COMPOSE_PROFILES=vc) in that compose file, so `up -d` needs that env var
# set or it silently no-ops on seed-vc specifically (confirmed live during
# this session's voice-path migration work).
# Deliberately NOT a hardcoded list of names. podman-compose's naming
# convention changed (ai-tts_seed-vc_1 vs ai-tts-seed-vc-1) and both forms can
# exist in one project at once -- a hardcoded name then either misses the
# container that is actually running or 500s on one that does not exist.
# tts_mounts.project_containers() asks by compose LABEL instead.
def _tts_containers() -> list:
    # TTS services only: the same compose project also holds the LLM workers
    # (llm-4070 / llm-r9700), and force-stopping TTS must not kill a text stage.
    found = [c for c in (tts_mounts.project_containers() or [])
             if tts_mounts.service_of(c) in tts_mounts.COMPOSE_SERVICES]
    # The R9700's TTS servers only while running: `podman restart` STARTS a
    # stopped container, and those are on demand. A running one has to go
    # too -- narration hands a dead server's batches to the survivors, so
    # restarting the 4070's alone would not stop the run.
    found += [c for c in (tts_mounts.project_containers(running_only=True) or [])
              if tts_mounts.service_of(c) in tts_mounts.EXTRA_TTS_SERVICES]
    return found if found else list(tts_mounts.COMPOSE_SERVICES)


# -- helpers -----------------------------------------------------------


def _book_dir(name: str, create: bool = True) -> Path:
    """One book's SOURCE data: its text, chapter and volume lists, uploads,
    covers, export settings, hygiene report (projects.source_dir --
    Data/Source_Data/ in the book layout). Notes, cast and scripts are
    vault.book_dir's; narration and exports audio_backend's.

    Takes the name rather than reading the loaded book from config, because
    several endpoints ask about a book that is NOT the loaded one -- the
    resumability inventory takes `?name=`, and append/replace work on a
    volume of a named book.

    The name reaches file names (`<name>.txt`) and, in older layouts, a
    folder, so it must be one plain path component (issue #57: `?name=../..`
    made folders and read .txt excerpts outside the project). `create=False`
    for a read that must not leave a folder behind.
    """
    _check_book_name(name)
    active = projects.active_project()
    path = projects.source_dir(active, name) if active is not None else config.output_dir()
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def _check_book_name(name) -> str:
    if (not isinstance(name, str) or not name.strip() or name in (".", "..")
            or any(ch in name for ch in "/\\\0")):
        raise HTTPException(400, "Not a book name.")
    return name


def _asked_book(name: str | None) -> str:
    """The book a GET's `?name=` asks about, or the loaded one without it.

    A name other than the loaded book's must already have its text on disk:
    these are reads, and none of them should answer for -- or create the
    folder of -- a book that does not exist (#57).
    """
    if not name:
        return config.book_name()
    _check_book_name(name)
    if name != config.load().get("book_name") and not (_book_dir(name, create=False) / f"{name}.txt").is_file():
        raise HTTPException(404, f"No book named {name!r}.")
    return name


def _book_text_path(name: str) -> Path:
    return _book_dir(name) / f"{name}.txt"


def _book_chapters_path(name: str) -> Path:
    return _book_dir(name) / f"{name}.chapters.json"


def _book_volumes_path(name: str) -> Path:
    return _book_dir(name) / f"{name}.volumes.json"


def _read_chapters(name: str) -> list:
    path = _book_chapters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No chapters detected yet -- run /api/chapters/detect first.")
    return json.loads(path.read_text(encoding="utf-8"))


def _read_volumes(name: str) -> list:
    """The books making up this project, newest last.

    Synthesizes a single volume-1 entry for a project ingested before series
    support existed, and deliberately does NOT write it back: a project that
    never gets a second book should stay byte-identical on disk. Only
    /api/ingest/append ever materializes this file.

    Boundaries are authoritative in chapters.json's `volume` key (absent
    means 1); this file only carries per-volume titles and provenance. If
    the two ever disagree, chapters.json wins.
    """
    path = _book_volumes_path(name)
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass

    text_path = _book_text_path(name)
    if not text_path.is_file():
        return []
    text = text_path.read_text(encoding="utf-8")
    chapters = []
    if _book_chapters_path(name).is_file():
        try:
            chapters = json.loads(_book_chapters_path(name).read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            chapters = []
    indices = [c["index"] for c in chapters] or [None]
    return [{
        "volume": 1,
        "title": name,
        "source_file": None,
        "source_sha256": None,
        "char_start": 0,
        # len(text), NOT the last chapter's end -- a book usually has back
        # matter after its final chapter, and volume 2's text starts after
        # all of it.
        "char_end": len(text),
        "chapter_start": indices[0],
        "chapter_end": indices[-1],
        "word_count": len(text.split()),
        "ingested_at": None,
    }]


def _rebase_chapters(new_chapters: list, offset: int, volume: int, total_len: int, floor: int = 0) -> list:
    """Shift a freshly-detected chapter list onto its place in the combined
    book text and tag it with its volume.

    Indices are deliberately left as-is, starting at 1: each book keeps its
    own chapter numbering, and the "B<n> " label prefix
    (character_modeling.merge_short_chapters) is what makes labels unique.

    `floor` is where the book's text begins in the combined text: a chapter
    detected inside leading newlines that were stripped off (a fixed-size
    split starts at 0) starts there instead of in the book before it.
    """
    rebased = []
    for chapter in new_chapters:
        rebased.append({
            **chapter,
            "start": max(chapter["start"] + offset, floor),
            "end": min(max(chapter["end"] + offset, floor), total_len),
            "volume": volume,
        })
    return rebased


def _convert_upload(dest: Path) -> tuple:
    """Saved upload -> (text, native_chapters|None, watermark_lines).

    Extracted verbatim from ingest() so append can reuse the exact same
    conversion, including the epub native-TOC special case and every 400 it
    raises -- since extended with a non-destructive watermark check.

    The hook DETECTS and returns the pages unchanged. main.py's CLI hook
    strips on the spot after asking at a prompt, which a single HTTP request
    can't do; here the detection is carried out as data and the decision
    happens later, in the UI, against the finished text (see
    text_hygiene.watermark_finding). Detection needs page boundaries, so it
    can only happen here -- but nothing is removed here.
    """
    ext = dest.suffix.lower()
    if ext in (".rar", ".zip"):
        raise HTTPException(400, "Archives aren't supported by the web ingest endpoint yet -- use main.py's CLI.")

    text, native_chapters = None, None
    if ext == ".epub":
        try:
            text, native_chapters = chapters.extract_epub(str(dest))
        except ValueError:
            text = None  # no native TOC -- fall through to the normal convert path

    detected = []

    def _capture(pages):
        leading, trailing = watermark.detect_repeating_blocks(pages)
        detected.extend(leading + trailing)
        return pages

    if text is None:
        converter = DocumentConverter(watermark_hook=_capture)
        try:
            result = converter.convert(str(dest))
        except (NotImplementedError, ValueError, FileNotFoundError) as e:
            raise HTTPException(400, f"Failed to convert {dest.name}: {e}")
        if isinstance(result, dict):
            raise HTTPException(400, "This file expanded into multiple books -- not supported by web ingest yet.")
        text = result
    return text, native_chapters, detected


def _characters_path(book_name: str) -> Path:
    return vault.book_dir(config.vault_path(), book_name) / "characters.json"


# The port a direct (non-tunnel) browser is expected to reach this on. The
# cross-origin check itself now lives in the _gate_request middleware and
# access.cross_origin_blocked() -- it used to be a per-endpoint dependency,
# which covered 12 of 42 mutating routes and missed 16 bodyless ones
# including "discard unused voices", while /api/chunking/reset beside them
# carried it. Same reasoning the middleware docstring already gives for
# authentication: a list you have to remember to join is a list that gets
# forgotten.
_ALLOWED_ORIGIN_PORT = 8000


def _job_log_dir():
    """The loaded project's Logs folder (Data/Logs), where every job's events
    are kept (jobs.JOB_LOGS_KEPT); None with no project loaded."""
    try:
        project = projects.active_project()
        return projects.logs_dir(project) if project is not None else None
    except Exception:
        return None


def _start_job(fn, book_name: str, kind: str, prepare=None) -> str:
    """jobs.start(), converting a same-book conflict into a clear 409
    instead of letting two jobs race on the same files -- see
    jobs.BookBusyError's docstring for why this matters even with
    resumability already in place. `kind` ("extract" | "enrich" | "chunk")
    lets a client that reconnects after a reload (GET /api/jobs/active)
    know which panel's progress bar/console to re-attach to.

    Also where a project switched to Breeze refuses the steps only the Qwen
    backend can run yet (audio_backend.QWEN_ONLY_JOBS) -- one gate rather
    than one per endpoint, so a new endpoint cannot forget it.
    """
    try:
        audio_backend.require_job(kind)
    except audio_backend.BackendError as e:
        raise HTTPException(409, str(e))
    if kind in ("narration", "narration_batch"):
        path = _characters_path(book_name)
        cast = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
        stale = voice_generation.outdated_cast_voices(book_name, cast)
        undone = {p.parent.name for p in undo.voices_to_redo(projects.active_project())} & set(stale)
        if undone:
            raise HTTPException(409, f"{len(undone)} voice(s) must be made again after an undo: "
                                     f"{', '.join(sorted(undone)[:6])}{' ...' if len(undone) > 6 else ''}. Their "
                                     f"earlier clips were no longer kept -- generate them on the Voices step first.")
        if stale:
            raise HTTPException(409, f"{len(stale)} voice(s) were made from an older Breeze design: "
                                     f"{', '.join(stale[:6])}{' ...' if len(stale) > 6 else ''}. Run Enrich voice "
                                     f"profiles (Step 2), then Generate all on the Voices step, before narrating -- "
                                     f"a book is never voiced by two generations of designs.")
    fn, never_started = undo_steps.for_job(fn)       # the whole job is one step to undo
    try:
        # `prepare` runs once the book is reserved (jobs.start): an operation
        # whose first half is synchronous never starts it on a busy book.
        job_id = jobs.start(fn, book_name=book_name, kind=kind, prepare=prepare, log_dir=_job_log_dir())
    except BaseException as e:
        never_started()
        if isinstance(e, jobs.BookBusyError):
            raise HTTPException(409, str(e))
        raise
    # Stamp the job's own log if this process is behind the code on disk. The
    # status banner is passive and only tells you about *now*; this log is what
    # gets read afterwards to explain a run that came out strange, and "it ran
    # the old code" is otherwise unrecoverable once the server is restarted.
    # A warning, not a block: refusing to start would be worse than running,
    # and the operator may have edited something irrelevant to this job.
    try:
        changed = code_version.changes_since(_SOURCE_SNAPSHOT, _SOURCE_ROOTS)
        if changed:
            job = jobs.get(job_id)
            if job is not None:
                job.push({"message": f"WARNING: {code_version.describe(changed, Path(__file__).resolve().parent.parent)} "
                                     f"This job is running the version loaded at server start."})
    except Exception:
        pass
    return job_id


@app.get("/api/jobs/active")
def active_jobs(book_name: str = None):
    """Any job(s) still running for a book -- lets the frontend, on page
    load, discover "there's already a job going" and re-attach its SSE
    listener + progress UI instead of only finding out via a 409 the next
    time someone clicks the button. Found live: a page reload mid-job left
    the backend running fine but the UI with no idea it was still going.
    """
    if not book_name:
        try:
            book_name = config.book_name()
        except RuntimeError:
            # A new project's first import runs before there is a book: it is
            # keyed by the crawl lock name (was a 500 for the whole import).
            book_name = _crawl_lock_name()
    return {"jobs": [{"job_id": j.id, "kind": j.kind} for j in jobs.active_for_book(book_name)]}


@app.get("/api/config")
def get_config():
    """The configured paths, plus the access mode so the UI can render
    itself read-only instead of offering buttons that will 403."""
    return {**config.load(), **access.describe()}


class ConfigUpdate(BaseModel):
    vault_path: str | None = None
    output_dir: str | None = None


@app.patch("/api/config")
def update_config(req: ConfigUpdate):
    """Repoint the vault/output directories.

    Both values are validated against an allowlist of roots (access.py)
    rather than taken as-is. They used to be: any absolute path was
    accepted, and vault_path is the tree POST /api/characters/reset deletes
    under -- so an unvalidated write here escalated straight to arbitrary
    deletion. Kept as a 400 with the allowed roots named, since the usual
    cause is a legitimate typo, not an attack.
    """
    updates = {}
    for field, value in (("vault_path", req.vault_path), ("output_dir", req.output_dir)):
        if value is None:
            continue
        try:
            updates[field] = access.check_path(value, field)
        except ValueError as e:
            raise HTTPException(400, str(e))
    return config.update(**updates)


# -- projects ----------------------------------------------------------------
# A project is one self-contained folder; see lib/projects.py. Loading one
# repoints the vault, the book text and BOTH TTS bind mounts at once, which is
# why it is a POST with a busy check rather than a settings field.


class NewProject(BaseModel):
    name: str
    root: str | None = None


class LoadProject(BaseModel):
    path: str


@app.get("/api/projects")
def list_projects(root: str | None = None):
    """Projects under `root` (the configured projects root by default).

    Also reports the loaded one, so the UI can render the switcher without a
    second call, and whether the TTS mounts actually point at it -- they can
    disagree after a manual podman restart, and the symptom of that
    (everything renders into the wrong project) is otherwise silent.
    """
    try:
        chosen = access.check_path(root, "root") if root else str(projects.projects_root())
    except ValueError as e:
        raise HTTPException(400, str(e))
    active = projects.active_project()
    return {"root": chosen, "projects": projects.discover(chosen),
            "current": str(active) if active else None,
            "mounts": tts_mounts.current_targets(),
            # Where the stack's Qwen voices link should point for the loaded
            # project (layout-aware); the UI warns when "mounts" disagrees.
            "voices_mount": str(projects.voices_dir(active, "qwen")) if active else None,
            # A project made before the book named its own folder keeps its
            # notes at the project root, where nothing looks for them now.
            # Not an error -- the data is intact and one move fixes it -- but
            # every stage reads as "not started" until it happens.
            "legacy_notes": bool(active is not None and projects.notes_at_project_root(active)),
            "audio_backend": audio_backend.active(active)}


@contextmanager
def _exclusive(what: str):
    """jobs.exclusive() as an HTTP answer: 409 naming what is running.

    One critical section with job admission (#7): the old check-then-switch
    let a job start between the check and the container recreate."""
    try:
        with jobs.exclusive(what):
            yield
    except jobs.JobsRunningError as e:
        raise HTTPException(409, f"Cannot {what} while something is running ({', '.join(e.kinds)}). "
                                 f"Wait for it to finish or cancel it first.")
    except jobs.BookBusyError as e:
        raise HTTPException(409, str(e))


@contextmanager
def _hold_book(name: str, message: str):
    """jobs.hold_book() as an HTTP answer: 409 with `message` (the endpoint's
    own wording) when a job runs for the book, or what else holds it."""
    try:
        with jobs.hold_book(name, "a change to the book"):
            yield
    except jobs.BookBusyError as e:
        raise HTTPException(409, message if "A job is running" in str(e) else str(e))


def _apply_project_files(path) -> tuple:
    """Write `path`'s LLM and TTS/seed-vc setups -- presets, links,
    endpoints.json -- without touching a container. Returns (extra services
    to bring up, services to leave stopped, note for the user or None, LLM
    services whose preset changed)."""
    note = None
    changed = []
    try:
        # The project's own setup on this install's cards (carried over by
        # vendor when it was made under other service names), or the starting files.
        changed = llm_setup.write(llm_setup.current(path) if llm_setup.stored(path) else None)
    except (llm_setup.SetupError, OSError) as e:
        note = f"This project's LLM setup could not be applied ({e}); using the starting presets."
        try:
            changed = llm_setup.write(None)
        except (llm_setup.SetupError, OSError) as e2:
            note += f" Those failed too: {e2}"
    try:
        run, stop = audio_setup.write(path)
        extra = [s for s in run if s in tts_mounts.EXTRA_TTS_SERVICES]
    except (audio_setup.SetupError, OSError) as e:
        extra, stop = None, []
        note = ((note + " ") if note else "") + f"Its TTS/seed-vc setup could not be applied ({e})."
    return extra, stop, note, changed


def _push_workers(path, only: str = None) -> list:
    """The project's setup for the workers' cards, sent to them (`only`: to
    that one worker): the LLM cards it stored (no measuring -- a worker whose
    presets are unchanged only confirms), and the audio servers on or off per
    backend. Best effort. An OFFLINE worker is not a problem (2026-10-13: one
    whose app was closed stopped the whole studio's start with eight copies of
    "connection refused"): it keeps what it has, its cards read Offline, and
    _catch_up_workers sends it this setup when it answers again. A worker that
    answers and refuses is one -- one line per distinct error."""
    problems, results = [], []
    try:
        if llm_setup.stored(path):
            results += worker_setup.apply_llm(llm_setup.current(path), measure=False, only=only)
    except (llm_setup.SetupError, OSError) as e:
        problems.append(f"LLM: {e}")
    try:
        results += audio_setup.worker_results(path, only=only)
    except (audio_setup.SetupError, OSError) as e:
        problems.append(f"audio: {e}")
    # Each individual request records its reachability. Reconcile the whole
    # push too: a later audio success must not erase an earlier LLM failure.
    addresses = {result["worker"] for result in results if result.get("worker")}
    if only is not None:
        addresses.add(only)  # a removed worker has no remaining setup to send
    for address in addresses:
        worker_setup._mark(address, any(r.get("offline") for r in results if r.get("worker") == address))
    return problems + worker_setup.summarize(results)


# How often an offline worker is looked for, while one is missing its setup.
WORKER_CATCH_UP_SECONDS = 30
_catch_up_thread = None
_catch_up_lock = threading.Lock()
# Serialize worker setup pushes, independently of job admission. A returning
# worker must recover even during a long render. Hold through setup saves so
# catch-up cannot overwrite an Apply with the previous project manifest.
_worker_push_lock = threading.Lock()
# Any push that finds a worker offline -- a project load, an LLM/TTS Setup Apply.
worker_setup.on_missed = lambda: _start_worker_catch_up()


def _start_worker_catch_up():
    global _catch_up_thread
    with _catch_up_lock:
        if _catch_up_thread is None or not _catch_up_thread.is_alive():
            _catch_up_thread = threading.Thread(target=_catch_up_workers, name="worker-catch-up", daemon=True)
            _catch_up_thread.start()


def _catch_up_worker(address: str) -> None:
    """Probe first, then read and push the current project under the worker
    setup lock. Recovery remains available while narration or LLM jobs run.
    """
    if not worker_setup.answers(address):
        return
    with _worker_push_lock:
        active = projects.active_project()
        if active is None:
            return
        problems = _push_workers(active, only=address)
        if address in worker_setup.missed():
            logging.getLogger("uvicorn.error").info(
                f"Worker {address} went offline during setup; recovery remains queued.")
            return
        logging.getLogger("uvicorn.error").info(
            f"Worker {address} is back: sent it {active.name}'s setup"
            + (f" ({'; '.join(problems)})" if problems else "") + ".")


def _catch_up_workers():
    """Retry offline workers, including during running jobs. Worker pushes
    serialize with project switches and setup Applies, not job admission.
    """
    while worker_setup.missed():
        time.sleep(WORKER_CATCH_UP_SECONDS)
        for address in worker_setup.missed():
            _catch_up_worker(address)


def _switch_project(path: Path) -> dict:
    """Make `path` the loaded project: its setups, mounts, containers, and
    its OWN book (#7). Caller holds _exclusive.

    All or nothing as far as it can be. The setup files are written before
    the containers are recreated (so they start on this project's presets with
    no second restart), and config moves to the new project only once the
    recreate worked. If it fails, the previous project's files and mounts are
    put back and its containers recreated, so the settings and the containers
    cannot be left disagreeing about which project is loaded.
    """
    previous = projects.active_project()
    extra, stop, note, changed = _apply_project_files(path)
    try:
        targets = tts_mounts.switch_to(path, extra=extra, stop=stop, recreate=changed)
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
        why = ("podman did not respond while recreating the containers"
               if isinstance(e, subprocess.TimeoutExpired) else str(e))
        if previous is not None and previous.resolve() == Path(path).resolve():
            # Reloading the loaded project (the server's own start-up does
            # this): "switching back" would be the same rebind again, and its
            # success was reported as a failure. Retry once, unless podman
            # timed out -- a second hang would double an already long wait.
            if isinstance(e, subprocess.TimeoutExpired):
                raise HTTPException(504, f"Could not start the model servers for {path.name}: {why}.")
            try:
                targets = tts_mounts.switch_to(path, extra=extra, stop=stop, recreate=changed)
            except (RuntimeError, ValueError, subprocess.TimeoutExpired) as e2:
                raise HTTPException(500, f"Could not start the model servers for {path.name}: {why}; "
                                         f"a second attempt failed too ({e2}). Check `podman ps`.")
            note = ((note + " ") if note else "") + f"The first attempt failed ({why}); the second worked."
        else:
            if previous is None:
                back = "There was no previous project to go back to -- check `podman ps`."
            else:
                try:
                    p_extra, p_stop, _, p_changed = _apply_project_files(previous)
                    tts_mounts.switch_to(previous, extra=p_extra, stop=p_stop, recreate=p_changed)
                    back = f"Switched back to {previous.name}; nothing changed."
                except Exception as e2:
                    back = (f"Switching back to {previous.name} failed too ({e2}) -- check `podman ps`, "
                            f"then load a project again.")
            raise HTTPException(504 if isinstance(e, subprocess.TimeoutExpired) else 500,
                                f"Could not switch to {path.name}: {why}. {back}")
    config.set_project(path, book_name=projects.book_of(path))
    narration.reset_voice_fingerprints()
    # Chapter copies left by assemblies before #52 (each chapter stored twice).
    if projects.book_of(path):
        try:
            freed = narration.remove_chapter_copies(series_migration._audio_trees(config.vault_path(), projects.book_of(path)))
            if freed:
                logging.getLogger("uvicorn.error").info(
                    f"{path.name}: removed duplicate chapter copies, {freed / 1e9:.2f} GB freed.")
        except OSError:
            pass
    with _worker_push_lock:
        problems = _push_workers(path)
    if problems:
        note = ((note + " ") if note else "") + "Not every worker took this project's setup: " + "; ".join(problems) + "."
    global _stack_error, _stack_warning
    # The model servers are up now, whatever failed or degraded at start.
    _stack_error = _stack_warning = None
    return {"mounts": targets, "note": note}


@app.post("/api/projects")
def create_project(req: NewProject):
    """New Project: make the folder, then the normal import flow fills it.

    The root is validated against the same allowlist that guards
    PATCH /api/config -- this is a user-supplied absolute path that the app
    will subsequently write gigabytes into and, via reset, delete under.

    Refused while any job runs, like loading one: switching recreates every
    container, the running job's included (#7). The new project starts with
    NO book selected -- keeping the previous one would resolve its paths
    inside the new project.
    """
    try:
        root = access.check_path(req.root, "root") if req.root else str(projects.projects_root())
    except ValueError as e:
        raise HTTPException(400, str(e))
    with _exclusive("create a project"):
        try:
            project_dir = projects.create(root, req.name)
            backend = audio_backend.set_active(project_dir, audio_backend.for_new_project())
        except FileExistsError as e:
            raise HTTPException(409, str(e))
        except (ValueError, OSError) as e:
            raise HTTPException(400, str(e))
        cfg = config.load()
        cfg["projects_root"] = str(root)
        config.save(cfg)
        try:
            switched = _switch_project(project_dir)
        except HTTPException as e:
            raise HTTPException(e.status_code, f"Project created at {project_dir}, but not loaded. {e.detail}")
    # What the Import step says when the user picks Breeze; here nobody picked it.
    note = ("This project uses Breeze TTS 2, the voice engine installed on this computer. Anything Breeze renders "
            "is for research and non-commercial use only.") if backend == "breeze" else ""
    return {"project": str(project_dir), "name": req.name, "note": " ".join(filter(None, [note, switched["note"]]))}


@app.post("/api/projects/load")
def load_project(req: LoadProject):
    """Switch to another project: its setups, both mounts, the containers,
    and its own book.

    Refused while ANY job is running, book or not. The rebind is a container
    down/up -- podman resolves a bind-mount source at creation, so there is no
    way to switch without it -- and that kills whatever is mid-render with a
    partial manifest and no explanation.
    """
    try:
        path = Path(access.check_path(req.path, "path"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not projects.is_project(path):
        raise HTTPException(400, f"{path} is not a project -- no {projects.MANIFEST_SUFFIX} manifest in it.")
    with _exclusive("switch projects"):
        switched = _switch_project(path)
    # Reported rather than raised: the project IS loaded and every non-TTS
    # stage works. What does not work is silent, so it has to be said.
    bound = tts_mounts.verify_bound(path)
    return {"project": str(path), "name": projects.load(path)["name"], "mounts": switched["mounts"],
            "bound": bound, "book": config.load().get("book_name"), "llm_setup": switched["note"]}


@app.get("/api/projects/migration-plan")
def project_migration_plan():
    """What migrating the configured book would move, without moving it.

    Worth looking at first: the notes tree is usually on a different
    filesystem from the projects root, which makes that leg a real copy of
    several gigabytes rather than a rename.
    """
    if projects.active_project() is not None:
        raise HTTPException(400, "This install is already on the per-project layout.")
    return migration.plan(config.book_name())


@app.post("/api/projects/migrate")
def project_migrate(root: str | None = None):
    """Move the configured book into its own project folder, once.

    A job rather than a plain request because it moves tens of gigabytes and
    the page must survive a reload while it runs.
    """
    if projects.active_project() is not None:
        raise HTTPException(400, "This install is already on the per-project layout.")
    name = config.book_name()
    try:
        chosen = access.check_path(root, "root") if root else str(projects.projects_root())
    except ValueError as e:
        raise HTTPException(400, str(e))

    def run(progress_callback, cancel_event):
        return migration.migrate(name, projects_root=chosen, progress_callback=progress_callback)

    job_id = _start_job(run, name, kind="migrate")
    return {"job_id": job_id}


class AudioBackendChoice(BaseModel):
    backend: str


def _audio_backend_state() -> dict:
    project = projects.active_project()
    return {"backend": audio_backend.active(project), "project": str(project) if project else None,
            "backends": [{"id": b, "label": audio_backend.LABELS[b]} for b in audio_backend.BACKENDS]}


@app.get("/api/audio-backend")
def get_audio_backend():
    """Which audio backend the loaded project renders with (Import step)."""
    return _audio_backend_state()


@app.post("/api/audio-backend")
def set_audio_backend(req: AudioBackendChoice):
    """Switch the loaded project between Qwen3-TTS + seed-vc and Breeze TTS 2.

    Moves nothing and deletes nothing: each backend has its own audio tree in
    the project (projects.BACKENDS), so switching only changes which tree the
    voice, narration and export steps work in. Refused while anything runs --
    a render that changed trees halfway through would write half a chapter
    into each.

    Then only the new backend's servers run (audio_setup.apply_backend): a
    Breeze project stops every Qwen and seed-vc server, and the reverse. A
    container that fails to start or stop does not undo the switch -- it is
    reported, and Apply in TTS Setup retries it.
    """
    try:
        audio_backend.validate(req.backend)
    except audio_backend.BackendError as e:
        raise HTTPException(400, str(e))
    with _exclusive("switch the audio backend"), _worker_push_lock:
        project = projects.active_project()
        if project is None:
            raise HTTPException(400, "No project loaded -- the audio backend is a project setting.")
        audio_backend.set_active(project, req.backend)
        narration.reset_voice_fingerprints()
        try:
            containers = audio_setup.apply_backend(project)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            containers = {"error": f"The TTS containers could not be switched over: {e}"}
    return {**_audio_backend_state(), "containers": containers}


@app.post("/api/projects/relocate-notes")
def relocate_notes_endpoint(book_name: str | None = None):
    """Move a pre-existing project's notes into the book's own subfolder.

    Projects created before the book named its own folder keep notes, cast
    and scripts at the project root. Nothing looks there now, so every stage
    reads as "not started" until this runs.

    Refused while any job is running: those directories are exactly what a
    chunking or extraction run writes into, and moving them mid-run leaves
    the job writing somewhere that no longer exists.
    """
    with _exclusive("move the notes"):
        project = projects.active_project()
        if project is None:
            raise HTTPException(400, "No project loaded.")
        # Falls back to the project's own name, which is what the original
        # migration forced the two to share.
        name = book_name or config.load().get("book_name") or project.name
        try:
            result = projects.relocate_notes(project, name)
        except FileExistsError as e:
            raise HTTPException(409, str(e))
        except (ValueError, OSError) as e:
            raise HTTPException(400, str(e))
        if not result["moved"]:
            raise HTTPException(400, "Nothing to move -- this project's notes are already in place.")
        # The notes brought narration/ and export/ along into the book's
        # folder; their place is the Qwen audio tree. Not mounted by any
        # container (only the root voices/ and audio/ are, and loading moved
        # those), so this needs no container restart -- skipped if a mounted
        # folder is somehow still at the root.
        legacy = projects.legacy_audio_layout(project, name)
        if legacy and not any(src.parent == project for src, _ in legacy):
            result["moved"] += projects.move_to_backend_layout(project, name)["moved"]
        config.set_book(name)
        return result


@app.get("/api/browse")
def browse_directories(path: str | None = None):
    """List the subdirectories of `path`, for the folder pickers.

    Directories only, and never file contents: this exists so somebody can
    point at a project or a voices folder without typing an absolute path.
    Gated by the same allowlist as the settings paths, which on an exposed
    instance stops a link-holder walking the disk and on a local run does not
    apply at all (see access.path_restricted) -- so someone whose projects
    live outside the projects root can still reach them. `roots` are the
    starting points the picker offers: the allowlist when restricted, real
    filesystem landmarks when not.

    `path` omitted starts at the projects root, because "import from another
    project" is what these pickers are almost always for.
    """
    roots = access.browse_roots()
    target = path or str(projects.projects_root())
    try:
        resolved = Path(access.check_path(target, "path"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not resolved.is_dir():
        raise HTTPException(400, f"{resolved} is not a directory.")

    entries = []
    try:
        for child in sorted(resolved.iterdir()):
            # Hidden directories are ours (.orphaned-notes-…, .Trash) or the
            # OS's, and listing them invites clicking into one.
            if not child.is_dir() or child.name.startswith("."):
                continue
            entries.append({"name": child.name, "path": str(child),
                            "is_project": projects.is_project(child)})
    except OSError as e:
        raise HTTPException(400, str(e))

    parent = str(resolved.parent)
    # At "/" the parent is "/" -- offering it is a row that does nothing.
    if resolved.parent == resolved:
        parent = None
    return {"path": str(resolved), "entries": entries, "roots": roots,
            "is_project": projects.is_project(resolved),
            "restricted": access.path_restricted(),
            # None when stepping up would leave the allowlist, so the picker
            # can hide the control rather than offer a click that 400s. On a
            # local run nothing is outside it, so this walks up to "/".
            "parent": parent if parent and _within_allowed(parent) else None}


def _within_allowed(candidate: str) -> bool:
    try:
        access.check_path(candidate, "path")
    except ValueError:
        return False
    return True


class ProjectSettings(BaseModel):
    cast_tiering: dict | None = None
    narration: dict | None = None


def _project_paths(project: Path) -> list:
    """[(what, path)] where this project's files ARE -- computed by the same
    helpers that read and write them, so the panel cannot describe a layout
    the code has moved on from (it showed `<project>/book/` and a root-level
    `narration/` long after both had moved)."""
    book = projects.book_of(project)
    rows = []
    if book:
        rows += [("source text, chapters, uploads, covers", projects.source_dir(project, book)),
                 ("notes, cast, scripts", projects.llm_dir(project, book))]
    legacy = dict(projects.legacy_audio_layout(project))
    for backend in projects.BACKENDS:
        label = audio_backend.LABELS[backend]
        for kind, path in (("reference clips", projects.voices_dir(project, backend)),
                           ("rendered clips", projects.audio_dir(project, backend))):
            # Not moved yet: show where it is now, not where it is going.
            old = next((src for src, dst in legacy.items() if dst == path), None)
            rows.append((f"{label}: {kind}", old or path))
        if book:
            rows.append((f"{label}: chapter audio", audio_backend.narration_dir(project, book, backend)))
            rows.append((f"{label}: exports", audio_backend.export_dir(project, book, backend)))
    rows.append(("logs", projects.logs_dir(project)))
    return [{"what": what, "path": str(path)} for what, path in rows]


@app.get("/api/projects/settings")
def get_project_settings():
    """What produced this project's artifacts.

    The half of #8 that makes a dormant project reproducible: open a series a
    year later and volume 4 is generated the way volumes 1-3 were, rather
    than with whatever the shipped defaults happen to be by then.

    `stages` is recorded when a stage RUNS, not when a dropdown moves, so it
    describes the artifacts on disk rather than somebody's last click.
    """
    project = projects.active_project()
    if project is None:
        return {"project": None, "manifest": None, "stages": {},
                "cast_tiering": {}, "narration": {}}
    settings = projects.load(project)
    manifest = projects.manifest_path(project)
    return {"project": str(project), "manifest": str(manifest) if manifest else None,
            "paths": _project_paths(project),
            # Not in the book layout yet: loading the project moves it (by rename).
            "legacy_layout": bool(projects.legacy_audio_layout(project) or projects.book_layout_moves(project)),
            # What the stack's Qwen voices link should point at (the paths popup compares).
            "voices_mount": str(projects.voices_dir(project, "qwen")),
            "stages": settings["stages"],
            "cast_tiering": settings["cast_tiering"],
            "narration": {**settings["narration"], "effective_min_chunk_chars": narration.min_chunk_chars()}}


@app.patch("/api/projects/settings")
def patch_project_settings(req: ProjectSettings):
    """Edit the settings a stage does not record for itself.

    Only the two that are chosen rather than run: the tiering thresholds and
    the narration chunk floor. Per-stage model and effort are deliberately
    not editable here -- they are a record of what ran, and letting them be
    typed in would turn that record back into a claim.
    """
    project = projects.active_project()
    if project is None:
        raise HTTPException(400, "No project loaded.")
    updates = {}
    if req.cast_tiering:
        updates["cast_tiering"] = {k: int(v) for k, v in req.cast_tiering.items()
                                   if k in ("min_chars", "min_chapters")}
    if req.narration:
        floor = req.narration.get("min_chunk_chars")
        if floor is not None:
            # Loud, because it is the one setting that invalidates a finished
            # render: the chunk hash is text|voice|seed|temperature, and a
            # different floor produces different text for the same lines.
            updates["narration"] = {"min_chunk_chars": max(0, int(floor))}
    if not updates:
        raise HTTPException(400, "Nothing to update.")
    saved = projects.save(project, updates)
    return {"cast_tiering": saved["cast_tiering"], "narration": saved["narration"]}


class ArchiveProject(BaseModel):
    dest: str
    path: str | None = None


class RestoreProject(BaseModel):
    archive: str
    root: str | None = None
    name: str | None = None


@app.post("/api/projects/archive")
def archive_project(req: ArchiveProject):
    """Write a project to one .tar with its audio stored as FLAC.

    A job because it re-encodes every clip -- roughly five minutes at eight
    workers for a finished book, and the page has to survive a reload.
    """
    target = Path(req.path) if req.path else projects.active_project()
    if target is None:
        raise HTTPException(400, "No project loaded, and no path given.")
    try:
        target = Path(access.check_path(str(target), "path"))
        dest = access.check_path(req.dest, "dest")
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not projects.is_project(target):
        raise HTTPException(400, f"{target} is not a project.")

    def run(progress_callback, cancel_event):
        return archive.archive(target, dest, progress_callback=progress_callback,
                               cancel_event=cancel_event)

    job_id = _start_job(run, projects.load(target)["name"], kind="archive")
    return {"job_id": job_id}


@app.get("/api/projects/archive-info")
def archive_info(path: str):
    """What is inside an archive, without unpacking it."""
    try:
        resolved = access.check_path(path, "path")
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        return archive.inspect(resolved)
    except (ValueError, OSError) as e:
        raise HTTPException(400, str(e))


@app.post("/api/projects/restore")
def restore_project(req: RestoreProject):
    """Unpack an archive into the projects root and decode its audio back.

    Does NOT load the result: restoring is not the same decision as
    switching, and switching restarts the TTS containers.
    """
    try:
        source = access.check_path(req.archive, "archive")
        root = access.check_path(req.root, "root") if req.root else str(projects.projects_root())
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        manifest = archive.inspect(source)
        target = archive.destination(manifest, root, req.name)
    except FileExistsError as e:
        raise HTTPException(409, str(e))
    except (ValueError, OSError, tarfile.TarError) as e:
        raise HTTPException(400, str(e))

    def run(progress_callback, cancel_event):
        return archive.restore(source, root, progress_callback=progress_callback, name=req.name)

    job_id = _start_job(run, target.name, kind="restore")
    return {"job_id": job_id}


class DeleteProject(BaseModel):
    path: str
    confirm: str            # the project's name, typed by the user


def _project_to_delete(raw: str) -> tuple:
    """(resolved path, name) of a project that may be deleted, or HTTPException."""
    try:
        path = Path(access.check_path(raw, "path"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not projects.is_project(path):
        raise HTTPException(400, f"{path} is not a project -- no {projects.MANIFEST_SUFFIX} manifest in it.")
    active = projects.active_project()
    if active is not None and active.resolve() == path:
        raise HTTPException(409, "This is the loaded project -- open another one first, then delete it.")
    return path, projects.load(path)["name"] or path.name


@app.get("/api/projects/delete-info")
def project_delete_info(path: str):
    """What a delete would remove, for the warning."""
    path, name = _project_to_delete(path)
    return {"path": str(path), "name": name, **projects.disk_usage(path)}


@app.post("/api/projects/delete")
def delete_project(req: DeleteProject):
    """Delete a project folder from disk -- text, notes, voices, audio, exports.

    Not the loaded project (its folders are mounted into the TTS containers),
    and not while anything runs (an archive job may be reading this one). The
    typed name is checked here too, so a stray request cannot do it alone.
    """
    path, name = _project_to_delete(req.path)
    if req.confirm.strip() != name:
        raise HTTPException(400, f"Type the project's name, {name!r}, to delete it.")
    with _exclusive("delete a project"):
        mounted = [t for t in tts_mounts.current_targets().values() if t]
        try:
            usage = projects.delete(path, protected=[projects.projects_root(), *mounted])
        except ValueError as e:
            raise HTTPException(409, str(e))
        except OSError as e:
            raise HTTPException(500, str(e))
    undo.forget(path)
    return {"deleted": str(path), "name": name, **usage}


# -- undo and redo (lib/undo.py; what is a step: undo_steps.py) ---------------
class UndoMove(BaseModel):
    position: int                    # how many of the listed steps stay done
    step: str | None = None          # the step the user saw named, so a list that moved on is refused
    accept_lost_voices: bool = False


@app.get("/api/undo")
def undo_history():
    return undo.describe(projects.active_project())


@app.post("/api/undo")
def undo_move(req: UndoMove):
    """Undo or redo to a point in the list. Answers `needs_voices` instead of
    acting when that needs voices no longer kept: the user decides first."""
    project = projects.active_project()
    if project is None:
        raise HTTPException(400, "Load a project first.")
    name = config.book_name() if config.load().get("book_name") else project.name
    with _hold_book(name, "Wait for the running job to finish, or stop it, before undoing."):
        try:
            done = undo.move(project, req.position, req.step, req.accept_lost_voices)
        except undo.VoicesGone as e:
            return {"needs_voices": e.names}
        except undo.UndoError as e:
            raise HTTPException(409, str(e))
        # An import names the loaded book; going back over one renames it back.
        title = (projects.load(project).get("source") or {}).get("title")
        if title and title != config.load().get("book_name"):
            config.set_book(title)
    return {**done, **undo.describe(project)}


# -- baked-in LLM prompts (Text processing -> Advanced) -----------------------
# Read-only for now, deliberately. Three things have to be true before these
# become editable, and none of them are yet:
#   1. Every one is read by llm.load_prompt() at IMPORT time into a module
#      constant, so an edit doesn't take effect until the process restarts.
#   2. Placeholders are filled with str.replace(), not str.format -- so a
#      renamed or deleted {placeholder} raises nothing at all. The prompt
#      just goes to the model with the literal "{chapter_text}" still in it
#      and the chapter missing, and the first sign of trouble is junk output
#      hours later. A save would have to validate the placeholder set.
#   3. This isn't a git repo, so "restore the default" means shipping a
#      pristine copy alongside the live one.
# Showing them costs none of that and answers the question that actually
# comes up ("what exactly is it asking the model?").
#
# `splits` records whether the LOADER honours the ---SEPARATOR--- marker, and
# is per-prompt data rather than inferred from the file, because those two
# disagree: four prompt files contain the marker and only scene_chunking
# splits on it. In the other three the marker is sent to the model as a
# literal line -- a leftover from a system/user-prompt refactor that was only
# finished for one loader. Harmless enough that two full books were produced
# through it, but the panel should say what happens, not what looks intended.

PROMPT_STAGES = [
    ("prompt_to_verify_chapters", "Step 1 -- chapter verification", "lib/chapters.py", True, False),
    ("prompt_to_extract_characters", "Step 2 -- Phase A, per-chapter character extraction", "lib/character_modeling.py", True, False),
    ("prompt_to_cluster_aliases", "Step 2 -- Phase B1, alias clustering", "lib/character_modeling.py", True, False),
    ("prompt_to_consolidate_character", "Step 2 -- Phase B2, per-character consolidation", "lib/character_modeling.py", True, False),
    ("prompt_to_infer_orphan_speaker_demographics", "Step 2 -- casting speakers with no profile", "lib/character_modeling.py", True, False),
    ("prompt_to_run_on_chunk", "Step 2 -- scene chunking / script generation", "lib/scene_chunking.py", True, True),
    ("prompt_to_enrich_voice_profile", "Step 2 -- Qwen voice profile enrichment", "lib/voice_enrichment.py", True, False),
    ("prompt_to_cast_breeze_voice", "Step 2 -- Breeze voice casting (design, set apart from similar voices)", "lib/breeze_casting.py", True, False),
    ("prompt_to_add_vocal_events", "Step 2 -- Breeze only: vocal events (laugh, sigh, ...) in the script", "lib/vocal_events.py", True, False),
    ("prompt_to_extend_script_direction", "Step 2 -- Extend to Breeze: directions for an already-chunked script", "lib/breeze_extend.py", True, False),
    # Kept and shown because they are still real prompts this project sends --
    # just not from anything in the repo. Their callers are one-off experiment
    # scripts that live outside version control (local/experiments/), so the
    # panel says so rather than naming a path a reader can't open.
    ("prompt_to_classify_line_emotions", "experiment script only", "local experiment script (not in repo)", False, False),
    ("prompt_to_identify_character_emotions", "experiment script only", "local experiment script (not in repo)", False, False),
]

# A real placeholder is a lowercase snake_case name in braces. Deliberately
# not string.Formatter().parse(): these are .replace() templates, so the JSON
# examples the prompts are full of ({"speaker": ...}) are ordinary text, and
# a format-based reading reports them as placeholders that need filling.
_PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


@app.get("/api/prompts")
def list_prompts():
    """Every prompt the pipeline sends, in pipeline order."""
    out = []
    for name, stage, used_by, live, splits in PROMPT_STAGES:
        path = llm.PROMPTS_DIR / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        has_marker = "---SEPARATOR---" in text
        out.append({
            "name": name,
            "stage": stage,
            "used_by": used_by,
            "live": live,
            "chars": len(text),
            "placeholders": sorted(set(_PLACEHOLDER_RE.findall(text))),
            "splits": splits and has_marker,
            "inert_marker": has_marker and not splits,
            "text": text,
        })
    return {"prompts": out, "editable": False,
            "note": "Read-only: these are loaded into module constants at import time, so an "
                    "edit wouldn't take effect until the server restarts."}


# -- pacing (Step 6) -----------------------------------------------------------


@app.get("/api/pacing")
def get_pacing(name: str = None):
    """This book's pacing settings, plus the defaults for a reset."""
    name = _asked_book(name)
    return {"book_name": name, "settings": pacing.load_settings(config.vault_path(), name),
            "defaults": pacing.DEFAULTS}


class PacingUpdate(BaseModel):
    settings: dict


@app.patch("/api/pacing")
def update_pacing(req: PacingUpdate):
    """Edit the pause rules. Values are clamped rather than rejected: these
    are millisecond durations a user is dragging around, and a typo should
    land on a sane number, not a 500."""
    name = config.book_name()
    undo.name_step("Change the pauses", joins=True)
    cleaned = {}
    for key, value in (req.settings or {}).items():
        if key not in pacing.DEFAULTS:
            continue
        if key == "enabled":
            cleaned[key] = bool(value)
        elif key == "silence_floor":
            cleaned[key] = min(0.5, max(0.001, float(value)))
        else:
            cleaned[key] = int(min(5000, max(0, float(value))))
    return {"settings": pacing.save_settings(config.vault_path(), name, cleaned)}


class ReassembleRequest(BaseModel):
    labels: list[str] | None = None
    skip_finished: bool = True


@app.post("/api/narration/reassemble")
def reassemble_endpoint(req: ReassembleRequest):
    """Re-splice finished chapters from their existing clips.

    Adopting a pacing change must not mean re-synthesizing anything: this
    reads rendered clips and rebuilds each chapter wav, no TTS and no LLM.
    Measured at ~1s per 17-minute chapter, because normalization is cached.
    """
    name = config.book_name()
    text = _book_text_path(name).read_text(encoding="utf-8")
    chapters = _read_chapters(name)
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    vault = config.vault_path()
    labels = req.labels or [u["label"] for u in character_modeling.merge_short_chapters(chapters, text=text)]

    def run(progress_callback, cancel_event):
        return narration.reassemble_chapters(
            vault, name, characters, labels, skip_finished=req.skip_finished,
            progress_callback=progress_callback, cancel_event=cancel_event)

    job_id = _start_job(run, name, kind="reassemble")
    return {"job_id": job_id, "chapters": len(labels)}


# -- background noise in pauses (Step 6) -------------------------------------------


def _all_unit_labels(name: str) -> list:
    text = _book_text_path(name).read_text(encoding="utf-8")
    return [u["label"] for u in character_modeling.merge_short_chapters(_read_chapters(name), text=text)]


def _noise_job(kind: str, fn):
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    vault, labels = config.vault_path(), _all_unit_labels(name)

    def run(progress_callback, cancel_event):
        return fn(vault, name, characters, labels, progress_callback=progress_callback, cancel_event=cancel_event)

    return {"job_id": _start_job(run, name, kind=kind), "chapters": len(labels)}


@app.post("/api/narration/noise-check")
def noise_check_endpoint():
    """Measure the pauses of every rendered clip (lib/noise_qc.py): which carry
    a noise bed, and where a chapter switches between clean and noisy clips --
    the switch is what is audible. Read-only; the report is saved to disk."""
    return _noise_job("noise_check", noise_qc.check)


@app.get("/api/narration/noise-report")
def noise_report_endpoint():
    """The last saved noise report for the loaded book, or {"report": null}."""
    name = config.book_name()
    return {"report": noise_qc.read_report(config.vault_path(), name) if name else None}


@app.post("/api/narration/denoise")
def denoise_endpoint():
    """Silence the pauses of every noisy clip, keep the originals, re-assemble
    the chapters that changed. Nothing is re-rendered."""
    return _noise_job("denoise", noise_qc.denoise)


@app.post("/api/narration/denoise/restore")
def denoise_restore_endpoint():
    """Undo Denoise: put every gated clip's original back and re-assemble."""
    return _noise_job("denoise", noise_qc.restore)


# -- export (Step 6) -----------------------------------------------------------


def _load_characters_or_none(name: str) -> list | None:
    path = _characters_path(name)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def _export_dir(name: str) -> Path:
    """Default destination: beside the narration it was made from -- in the
    active backend's audio tree, so a Breeze export never lands among Qwen's."""
    return audio_backend.export_dir(config.vault_path(), name)


def _resolve_destination(name: str, custom: str = None) -> Path:
    """Where a volume's .m4b is written. A custom path is validated against
    the same allowlist as the vault, because this is a user-supplied
    absolute path that the server then writes to."""
    if not custom:
        return _export_dir(name)
    try:
        return Path(access.check_path(custom, "export_dir"))
    except ValueError as e:
        raise HTTPException(400, str(e))


def _volume_source_file(name: str, entry: dict) -> Path | None:
    """The uploaded ebook a volume came from, for pulling its cover art.

    volumes.json records source_file only for books added through
    /api/ingest/append -- volume 1 of an older project has it as null, so
    fall back to the upload named after the book, which is what ingest()
    saves it as.
    """
    upload_dir = _book_dir(name) / "_uploads"
    recorded = entry.get("source_file")
    if recorded:
        candidate = upload_dir / Path(recorded).name
        if candidate.is_file():
            return candidate
    candidate = next((p for p in sorted(upload_dir.glob(f"{name}.*"))
                      if p.suffix.lower() != ".txt"), None)
    return candidate


def _covers_dir(name: str) -> Path:
    """Where a book's cover art lives: with the shared book files, not in an
    audio tree. A cover is not audio, both backends export with it, and the
    metadata naming it (<book>.export.json) is shared too."""
    return _book_dir(name) / "covers"


def _cover_roots(name: str) -> list:
    """Every folder a cover may sit in: the shared one, and the export folders
    covers were written to before it existed (each backend's, and the book
    folder's own on the old layout)."""
    roots = [_covers_dir(name), _book_dir(name) / "export"]
    roots += [export for _, _, export in audio_backend.book_audio_trees(config.vault_path(), name)]
    return roots


def _cover_file(name: str, values: dict) -> Path | None:
    """The cover a volume's metadata names, or None.

    New covers are stored by file name. Older metadata holds an absolute path
    into an export folder, which the move into qwen/ left pointing at the old
    place -- so a stale path is looked up by its file name in every folder a
    cover may be in, rather than reported missing (which re-imported the
    ebook's cover over one the user had uploaded). Only files inside those
    folders count: the stored value is user-influenced."""
    stored = values.get("cover")
    if not stored:
        return None
    roots = [r.resolve() for r in _cover_roots(name)]
    candidates = [Path(stored)] if Path(stored).is_absolute() else []
    candidates += [r / Path(stored).name for r in roots]
    for path in candidates:
        target = path.resolve()
        if target.is_file() and any(target.is_relative_to(r) for r in roots):
            return target
    return None


def _ensure_cover(name: str, entry: dict, values: dict) -> str | None:
    """A volume's cover: whatever is stored, else imported from the ebook.

    Imported on demand rather than at ingest so it also works for the books
    already in the project, and cached on disk so the archive is opened once.
    """
    found = _cover_file(name, values)
    if found is not None:
        return str(found)
    number = entry.get("volume") or 1
    found = export.extract_cover(_volume_source_file(name, entry), _covers_dir(name) / f"cover-v{number}")
    if found is None:
        return None
    export.write_metadata(_book_dir(name), name, number, {"cover": found.name})
    return str(found)


@app.get("/api/export/cover")
def export_cover_image(volume: int, name: str = None):
    """Serve a volume's cover for the panel's thumbnail. Path-guarded like
    every other file-serving route: the stored value is user-influenced."""
    name = _asked_book(name)
    stored = export.read_metadata(_book_dir(name), name).get(str(volume), {})
    target = _cover_file(name, stored)
    if target is None:
        raise HTTPException(404, "No cover for that volume.")
    media = "image/png" if target.suffix.lower() == ".png" else "image/jpeg"
    return FileResponse(target, media_type=media)


@app.get("/api/export/status")
def export_status(name: str = None):
    """Per-volume: what would be packaged, the editable metadata, and
    whatever has already been exported."""
    name = _asked_book(name)
    text_path = _book_text_path(name)
    if not text_path.is_file():
        return {"book_name": name, "volumes": []}
    text = text_path.read_text(encoding="utf-8")
    chapters = _read_chapters(name)
    stored = export.read_metadata(_book_dir(name), name)
    out_dir = _export_dir(name)

    volumes = []
    for entry in _read_volumes(name):
        number = entry.get("volume") or 1
        rendered = export.volume_chapters(config.vault_path(), name, text, chapters, number,
                                          characters=_load_characters_or_none(name),
                                          with_positions=False)
        values = stored.get(str(number), {})
        cover = _ensure_cover(name, entry, values)
        target = out_dir / f"{export_filename(values, entry, name, number)}"
        volumes.append({
            "volume": number,
            "source_title": entry.get("title"),
            "metadata": values,
            "cover": bool(cover),
            "cover_source": "imported from the ebook" if cover and not values.get("cover") else None,
            "chapters": len(rendered),
            "seconds": sum(c["seconds"] for c in rendered),
            "titles": [t for c in rendered for _, t in (c.get("marks") or [(0.0, c["title"])])],
            # For the speed preview: which rendered chapter files exist, by label.
            "chapter_files": [{"label": c["label"], "title": c["title"]} for c in rendered],
            "exported": {"path": str(target), "bytes": target.stat().st_size,
                         "modified": target.stat().st_mtime} if target.is_file() else None,
            # The one-file-per-chapter export, which sits beside the .m4b and
            # is just as finished a product -- reporting only the .m4b read a
            # book exported that way as never exported.
            "chapters_exported": _chapter_export_state(out_dir / chapter_export_dirname(values, entry, name, number)),
        })
    return {"book_name": name, "volumes": volumes, "default_dir": str(out_dir),
            "bitrate": export.DEFAULT_BITRATE, "speed": _export_speed(), "speed_range": export.SPEED_RANGE}


def _export_speed() -> float:
    """The project's last export speed for the active backend (1.0 if none)."""
    project = projects.active_project()
    if project is None:
        return 1.0
    stored = (projects.load(project).get("export_speed") or {}).get(audio_backend.active(project))
    return float(stored) if isinstance(stored, (int, float)) else 1.0


def _resolve_export_speed(requested) -> float:
    """The speed this export runs at: the request's (validated, and remembered
    for this project and backend), else the remembered one."""
    if requested is None:
        return _export_speed()
    try:
        speed = export.check_speed(requested)
    except export.ExportError as e:
        raise HTTPException(400, str(e))
    project = projects.active_project()
    if project is not None:
        backend = audio_backend.active(project)
        projects.save(project, lambda current: {
            "export_speed": {**(current.get("export_speed") or {}), backend: speed}})
    return speed


def _export_stem(values: dict, volume_entry: dict, book_name: str, number: int) -> str:
    title = (values.get("title") or "").strip() or (volume_entry.get("title") or f"{book_name} {number}")
    safe = "".join(ch for ch in title if ch.isalnum() or ch in " -_.,'()").strip()
    return safe.rstrip(" .") or f"Volume {number}"


def export_filename(values: dict, volume_entry: dict, book_name: str, number: int) -> str:
    return f"{_export_stem(values, volume_entry, book_name, number)}.m4b"


def _chapter_export_state(folder: Path) -> dict | None:
    files = [f for f in folder.iterdir() if f.is_file() and export._CHAPTER_FILE.match(f.name)] if folder.is_dir() else []
    if not files:
        return None
    return {"path": str(folder), "files": len(files), "bytes": sum(f.stat().st_size for f in files),
            "modified": max(f.stat().st_mtime for f in files)}


def chapter_export_dirname(values: dict, volume_entry: dict, book_name: str, number: int) -> str:
    """The folder the per-chapter export writes into. Same name as the .m4b
    would carry, without the extension, so the two sit side by side."""
    return _export_stem(values, volume_entry, book_name, number)


class ExportMetadata(BaseModel):
    volume: int
    title: str | None = None
    author: str | None = None
    series: str | None = None
    series_index: str | None = None
    year: str | None = None
    comment: str | None = None


@app.patch("/api/export/metadata")
def update_export_metadata(req: ExportMetadata):
    """Edit one volume's finished-product metadata.

    Kept apart from volumes.json, which records how the book was INGESTED --
    its title there is derived from the source filename and reads like
    "The Forgotten Faithful (Jez Cajiao) (z-library.sk, 1lib.sk, z-lib.sk)".
    Useful as provenance, unusable on a deliverable.
    """
    name = config.book_name()
    values = {k: v for k, v in req.model_dump().items() if k != "volume" and v is not None}
    stored = export.write_metadata(_book_dir(name), name, req.volume, values)
    return {"volume": req.volume, "metadata": stored.get(str(req.volume), {})}


@app.post("/api/export/cover")
def upload_export_cover(volume: int = Form(...), file: UploadFile = File(...)):
    """Cover art for one volume, embedded on the next export."""
    suffix = Path(file.filename).suffix.lower()
    if suffix not in export.COVER_SUFFIXES:
        raise HTTPException(400, f"Cover must be one of {', '.join(sorted(export.COVER_SUFFIXES))}.")
    name = config.book_name()
    dest = _covers_dir(name) / f"cover-v{volume}{suffix}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as handle:
        shutil.copyfileobj(file.file, handle)
    export.write_metadata(_book_dir(name), name, volume, {"cover": dest.name})
    return {"volume": volume, "cover": str(dest)}


class ExportRequest(BaseModel):
    volume: int
    # `str | None`, not `str = None`: the UI sends an explicit null for an
    # empty folder field, and a bare default types the field as str, so
    # Pydantic 422s on null with a message the frontend then rendered as
    # "[object Object]".
    destination: str | None = None
    bitrate: str | None = None
    speed: float | None = None     # playback speed, export.SPEED_RANGE; None = the remembered one


@app.post("/api/export/volume")
def export_volume_endpoint(req: ExportRequest):
    """Package one volume into a single .m4b, as a background job."""
    name = config.book_name()
    text = _book_text_path(name).read_text(encoding="utf-8")
    chapters = _read_chapters(name)
    stored = export.read_metadata(_book_dir(name), name)
    values = stored.get(str(req.volume), {})
    entry = next((v for v in _read_volumes(name) if (v.get("volume") or 1) == req.volume), None)
    if entry is None:
        raise HTTPException(404, f"No volume {req.volume} in this project.")

    out_dir = _resolve_destination(name, req.destination)
    destination = out_dir / export_filename(values, entry, name, req.volume)
    cover = _cover_file(name, values)
    tags = export.tags_for(values, entry.get("title") or name, audio_backend.active())
    speed = _resolve_export_speed(req.speed)
    vault = config.vault_path()

    def run(progress_callback, cancel_event):
        return export.export_volume(
            vault, name, text, chapters, req.volume, destination=destination, tags=tags,
            cover=cover, characters=_load_characters_or_none(name),
            bitrate=req.bitrate or export.DEFAULT_BITRATE, speed=speed,
            progress_callback=progress_callback, cancel_event=cancel_event)

    job_id = _start_job(run, name, kind="export")
    return {"job_id": job_id, "destination": str(destination)}


@app.post("/api/export/chapters")
def export_chapters_endpoint(req: ExportRequest):
    """Write one file per chapter into a folder, as a background job.

    The other delivery shape, for a serial released an episode at a time.
    Same finished audio, same encoder settings and the same chapter marks the
    .m4b would embed -- it only differs in where the cuts land on disk.
    """
    name = config.book_name()
    text = _book_text_path(name).read_text(encoding="utf-8")
    chapters = _read_chapters(name)
    stored = export.read_metadata(_book_dir(name), name)
    values = stored.get(str(req.volume), {})
    entry = next((v for v in _read_volumes(name) if (v.get("volume") or 1) == req.volume), None)
    if entry is None:
        raise HTTPException(404, f"No volume {req.volume} in this project.")

    # A folder of its own, named like the .m4b would be, so both exports can
    # sit in the same destination without either one hiding the other.
    out_dir = _resolve_destination(name, req.destination) / chapter_export_dirname(
        values, entry, name, req.volume)
    cover = _cover_file(name, values)
    tags = export.tags_for(values, entry.get("title") or name, audio_backend.active())
    speed = _resolve_export_speed(req.speed)
    vault = config.vault_path()

    def run(progress_callback, cancel_event):
        return export.export_chapters(
            vault, name, text, chapters, req.volume, destination=out_dir, tags=tags,
            cover=cover, characters=_load_characters_or_none(name),
            bitrate=req.bitrate or export.DEFAULT_BITRATE, speed=speed,
            progress_callback=progress_callback, cancel_event=cancel_event)

    job_id = _start_job(run, name, kind="export")
    return {"job_id": job_id, "destination": str(out_dir)}


@app.get("/api/export/download")
def download_export(volume: int, name: str = None):
    """Serve a finished .m4b. Path-guarded like every other audio route."""
    name = _asked_book(name)
    stored = export.read_metadata(_book_dir(name), name)
    entry = next((v for v in _read_volumes(name) if (v.get("volume") or 1) == volume), None)
    if entry is None:
        raise HTTPException(404, "Unknown volume.")
    root = _export_dir(name).resolve()
    target = (root / export_filename(stored.get(str(volume), {}), entry, name, volume)).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise HTTPException(404, "Nothing exported for that volume yet.")
    return FileResponse(target, media_type="audio/mp4", filename=target.name)


# -- text hygiene (Import) -----------------------------------------------------


def _book_hygiene_path(name: str) -> Path:
    return _book_dir(name) / f"{name}.hygiene.json"


def _read_watermark_lines(name: str) -> list:
    path = _book_hygiene_path(name)
    if not path.is_file():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("watermark_lines") or []
    except (ValueError, OSError):
        return []


def _write_watermark_lines(name: str, lines: list, merge: bool = False) -> None:
    """Persist what the conversion-time watermark check found.

    Persisted because it is the one finding that CANNOT be recomputed later:
    detection needs page boundaries, and by the time anything reads the book
    again there is only one long string. Merged on append so a second source
    PDF's watermark doesn't erase the first one's -- the lines are matched
    literally, so a stale entry simply stops matching anything.
    """
    existing = _read_watermark_lines(name) if merge else []
    combined = list(dict.fromkeys([*existing, *(l.strip() for l in lines if l.strip())]))
    if not combined and not _book_hygiene_path(name).is_file():
        return  # nothing found and nothing stored -- don't create the file
    fileio.atomic_write_text(_book_hygiene_path(name), json.dumps({"watermark_lines": combined}, indent=2))


def _hygiene_report(name: str, text: str = None) -> dict:
    """Everything flagged in the current book text. Recomputed per call
    rather than cached: it runs in ~0.3s on a 2M-character book, and a cache
    would only create a way for the report to disagree with the text."""
    if text is None:
        path = _book_text_path(name)
        if not path.is_file():
            return {"findings": [], "total": 0}
        text = path.read_text(encoding="utf-8")
    findings = text_hygiene.scan(text)
    watermark_finding = text_hygiene.watermark_finding(text, _read_watermark_lines(name))
    if watermark_finding:
        findings.insert(0, watermark_finding)
    return {"findings": findings, "total": sum(f["count"] for f in findings)}


def _book_has_downstream_work(name: str) -> bool:
    """Has anything been produced FROM the text yet?

    Cleaning the text shifts every character offset after the first edit, so
    it is only safe before extraction/chunking/narration have keyed anything
    to those offsets. chapters.json deliberately doesn't count -- it is
    regenerated in one free click, and the apply path clears it.
    """
    book_dir = vault.book_dir(config.vault_path(), name)
    if not book_dir.is_dir():
        return False
    if (book_dir / "characters.json").is_file() or (book_dir / "Characters").is_dir():
        return True
    # A narration folder that exists and holds anything: the book layout makes
    # every backend's empty Narration/ up front.
    if (book_dir / "script").is_dir() or any(
            narration.is_dir() and any(narration.iterdir())
            for _, narration, _ in audio_backend.book_audio_trees(config.vault_path(), name)):
        return True
    return any(book_dir.glob("Chapter *"))


@app.get("/api/hygiene")
def get_hygiene(name: str = None):
    """What's in the text that shouldn't be spoken. Read-only and always safe
    to call, whatever stage the book is at."""
    name = _asked_book(name)
    report = _hygiene_report(name)
    return {
        **report,
        "book_name": name,
        "can_apply": not _book_has_downstream_work(name),
        "blocked_reason": (
            "" if not _book_has_downstream_work(name) else
            "Characters or audio have already been generated from this text. Editing it now would "
            "shift every offset they were built against, so cleanup is only offered before that work starts."
        ),
    }


class HygieneApply(BaseModel):
    rules: list[str]


@app.post("/api/hygiene/apply")
def apply_hygiene(req: HygieneApply):
    """Rewrite the book text with the chosen rules applied.

    Chapter boundaries are dropped rather than rebased: a removal shifts
    every offset after it, and re-detecting is one free click, while a
    silently-wrong boundary is a whole chapter of misaligned audio. Volume
    ranges ARE rebuilt (via _rebuild_book), because those must stay correct
    for a series and are derivable from the per-volume pieces.
    """
    name = config.book_name()
    with _hold_book(name, "A job is running for this book -- wait for it to finish first."):
        if _book_has_downstream_work(name):
            raise HTTPException(409, get_hygiene(name)["blocked_reason"])
        if not req.rules:
            raise HTTPException(400, "No cleanup rules selected.")

        unknown = [r for r in req.rules if r not in text_hygiene.RULES_BY_ID and r != text_hygiene.WATERMARK_RULE_ID]
        if unknown:
            raise HTTPException(400, f"Unknown cleanup rule(s): {', '.join(unknown)}")

        volumes = _read_volumes(name)
        pieces = _volume_source_texts(name, volumes)
        watermark_lines = _read_watermark_lines(name)

        totals, cleaned = {}, []
        for piece in pieces:
            piece, applied = text_hygiene.apply(piece, [r for r in req.rules if r != text_hygiene.WATERMARK_RULE_ID])
            if text_hygiene.WATERMARK_RULE_ID in req.rules:
                piece, removed = text_hygiene.apply_watermark(piece, watermark_lines)
                applied[text_hygiene.WATERMARK_RULE_ID] = removed
            for rule, n in applied.items():
                totals[rule] = totals.get(rule, 0) + n
            cleaned.append(piece)

        # Empty chapters map => _rebuild_book emits no chapters, which is the
        # intent: they're being invalidated, not carried over.
        combined, _, rebuilt, _ = _rebuild_book(name, volumes, cleaned, {})
        fileio.atomic_write_text(_book_text_path(name), combined)
        fileio.atomic_write_text(_book_volumes_path(name), json.dumps(rebuilt, indent=2))
        _book_chapters_path(name).unlink(missing_ok=True)

        return {
            "book_name": name,
            "applied": totals,
            "chapters_cleared": True,
            "word_count": len(combined.split()),
            "volumes": rebuilt,
            **_hygiene_report(name, combined),
        }


# -- model server addresses (Import -> Advanced) ------------------------------


@app.get("/api/endpoints")
def get_endpoints():
    """Where each of the three model servers currently lives, and why.

    `locked_by_env` means the address came from the environment (a deployed
    run pinning it), so the UI should render that row read-only rather than
    accepting an edit it would then ignore.
    """
    return {"services": endpoints.describe()}


class EndpointBackend(BaseModel):
    base_url: str
    enabled: bool = True
    label: str = ""


class EndpointUpdate(BaseModel):
    backends: list[EndpointBackend]


@app.patch("/api/endpoints/{service}")
def update_endpoints(service: str, req: EndpointUpdate):
    """Repoint one service. No allowlist check here, unlike PATCH /api/config:
    a path there is something this server *deletes under*, while an address
    here is something it sends requests to, and the entire point of the
    setting is naming an arbitrary machine on the LAN. It stays behind the
    read-only gate and the local-origin check.
    """
    try:
        endpoints.set_backends(service, [b.model_dump() for b in req.backends])
    except endpoints.EndpointError as e:
        raise HTTPException(400, str(e))
    return {"services": endpoints.describe()}


class EndpointProbe(BaseModel):
    base_url: str | None = None


@app.post("/api/endpoints/{service}/test")
def test_endpoint(service: str, req: EndpointProbe):
    """Is anything answering there? Tests the address in the box, which is
    not necessarily the saved one -- the point is finding out before saving.
    Mutating verb so the read-only gate covers it: it makes an outbound
    request to a caller-supplied address."""
    try:
        return endpoints.probe(service, req.base_url)
    except endpoints.EndpointError as e:
        raise HTTPException(400, str(e))


# -- workers: other machines lending their GPUs (lib/workers.py) ----------------

class WorkerAdd(BaseModel):
    address: str
    token: str


class WorkerRef(BaseModel):
    address: str


@app.get("/api/workers")
def list_workers():
    """The workers added here, each asked how it is (a short wait; one that is
    off reads as unreachable, not as an error). Tokens never leave this server."""
    out = []
    for w in workers.load():
        try:
            info = workers.status(w["address"], w["token"])
            state = {"reachable": True, "in_flight": info.get("in_flight", 0), "gpus": info.get("gpus", [])}
        except workers.WorkerError as e:
            state = {"reachable": False, "detail": str(e)}
        out.append({"address": w["address"], "label": w["label"],
                    "services": [{k: s[k] for k in ("service", "kind", "label")} for s in w["services"]], **state})
    return {"workers": out}


@app.post("/api/workers")
def add_worker(req: WorkerAdd):
    """Add a worker: checked with its token first, then its servers join the
    pools (endpoints.json). Behind the read-only gate like every write."""
    try:
        w = workers.add(req.address, req.token)
    except workers.WorkerError as e:
        raise HTTPException(400, str(e))
    return {"address": w["address"], "services": [s["service"] for s in w["services"]]}


@app.post("/api/workers/remove")
def remove_worker(req: WorkerRef):
    try:
        workers.remove(req.address)
    except workers.WorkerError as e:
        raise HTTPException(400, str(e))
    return {"removed": req.address}


class ConnectionTest(BaseModel):
    address: str | None = None


@app.post("/api/topology/test")
def test_connection(req: ConnectionTest):
    """Model servers' Test button: this computer (no address) or one worker --
    whether it answers, how fast, and which of its servers are up."""
    import cards
    project = projects.active_project()
    expected = ("llm", *audio_setup.kinds_for(audio_backend.active(project))) if project else cards.KINDS
    return worker_setup.test_connection(req.address, cards.load(), expected)


@app.get("/api/topology")
def get_topology():
    """Every computer whose model servers this studio uses -- this one and each
    worker -- with their cards and the servers on each: answering or not, in
    the pools or not, requests in flight. For the Model servers panel."""
    import cards
    return worker_setup.topology(cards.load(), resource_monitor.query_gpus(), dict(llm._inflight))


# -- resource/job monitor -----------------------------------------------------


def _app_version() -> str:
    try:
        with open(Path(__file__).resolve().parent.parent / "pyproject.toml", "rb") as f:
            return tomllib.load(f)["project"]["version"]
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return "unknown"


APP_VERSION = _app_version()
# Tells one server process from the next. The pid cannot: in a container
# every server is pid 1, so a desktop app adopting "its" server by pid would
# take any later one for it.
INSTANCE_ID = uuid.uuid4().hex
# Podman writes this file into every container: how the desktop app tells the
# container's server from a ./run.sh that took the port first.
IN_CONTAINER = Path("/run/.containerenv").exists()


@app.get("/api/identity")
async def identity():
    """Who is answering on this port -- for the desktop app, which must tell
    its own server from an unrelated one before loading it into a window
    that has a privileged bridge. Cheap on purpose: /api/status reads NVML
    and the model servers. `pid` lets the app match the listener to the
    process it started; `jobs` (every book's, unlike /api/jobs/active) and
    `busy` (an exclusive operation such as a project switch) are what
    quitting the app has to warn about.

    async on purpose: the desktop app polls this to tell a dead server from a
    busy one, and a sync handler waits for a free threadpool worker -- exactly
    what a busy server does not have."""
    return {"app": "audiobook-studio", "version": APP_VERSION, "pid": os.getpid(), "instance": INSTANCE_ID,
            "container": IN_CONTAINER, "jobs": jobs.running(), "busy": jobs.exclusive_holder(),
            "stack_error": _stack_error, "stack_warning": _stack_warning}


@app.post("/api/model-servers/stop")
def stop_model_servers():
    """Stop every model server -- the desktop app, quitting, before it stops
    this server's own container. Refused while anything runs, like a switch."""
    with _exclusive("stop the model servers"):
        try:
            tts_mounts.stop_all()
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            raise HTTPException(500, str(e))
    return {"stopped": True}


@app.get("/api/status")
def get_status():
    """VRAM + which model (if any) is resident in each of the three local
    services + how many jobs are currently running -- item 3 of the
    feedback pass (the "resource monitor" panel the mockup had but Phase 1
    didn't wire up). Each check is independently try/excepted so one
    unreachable service degrades that one field, not the whole response.
    """
    result = {"vram": None, "llm_model": None, "tts_model": None, "seed_vc_available": None, "active_jobs": len(jobs.list_active())}
    # Which model servers this install has, by kind (lib/cards.py) -- the UI names them.
    result["services"] = cards.summary()
    # Whether this process is still running the code that is on disk. Polled
    # here rather than given its own endpoint so the UI cannot forget to ask:
    # the failure it catches is silent by nature, and a warning nobody fetches
    # is the same as no warning.
    try:
        _changed = code_version.changes_since(_SOURCE_SNAPSHOT, _SOURCE_ROOTS)
        result["code_stale"] = {
            "count": len(_changed),
            "files": [c["path"] for c in _changed],
            "message": code_version.describe(_changed, Path(__file__).resolve().parent.parent),
        } if _changed else None
    except Exception:
        result["code_stale"] = None
    # `vram` stays the NVIDIA card: it is the one TTS runs on, so it is the
    # one that decides whether a render fits. `gpus` adds every card, because
    # the pooled LLM spans the R9700 too and the panel otherwise cannot see it.
    try:
        vram = resource_monitor.query_vram()
        result["vram"] = {k: round(v / (1024 * 1024)) for k, v in vram.items()}  # bytes -> MiB
    except Exception:
        pass
    try:
        result["gpus"] = [{"name": g["name"], "pci": g["pci"],
                           **{k: round(g[k] / (1024 * 1024)) for k in ("total", "used", "free")}}
                          for g in resource_monitor.query_gpus()]
    except Exception:
        result["gpus"] = []
    # Whatever is resident, on any backend -- not just this project's presets.
    # An OpenCode session's 27B holds the 4070 exactly as Gemma would.
    try:
        result["llm_model"] = ", ".join(llm.loaded_models()) or None
    except Exception:
        pass
    result.update(_audio_status())
    return result


# Seconds a status check waits for one model server. The UI polls every 3 s.
STATUS_PROBE_TIMEOUT = 3


def _audio_status() -> dict:
    """The TTS light: whether a model is resident on the ACTIVE backend's
    servers that are switched on -- nothing else is asked (2026-10-14).

    It asked Qwen's server in a Breeze project, where that container is
    stopped: its name no longer resolves on the container network, so every
    /api/status waited 2.5-5 s for the lookup to fail. The UI's 3 s poll then
    stacked them (7 in flight, up to 21 s each), they filled Chromium's
    per-server request slots, and the page's audio -- the lowest priority --
    never got one: voice samples and chapters stopped playing after a few."""
    if audio_backend.active() == "breeze":
        loaded = None
        for url in breeze_tts.servers():
            try:
                loaded = breeze_tts.loaded_model(url, timeout=STATUS_PROBE_TIMEOUT)
            except Exception:
                continue
            if loaded:
                break
        return {"tts_model": loaded, "seed_vc_available": None}     # Breeze has no seed-vc
    out = {"tts_model": None, "seed_vc_available": None}
    try:
        out["tts_model"] = tts.loaded_model(timeout=STATUS_PROBE_TIMEOUT)
    except Exception:
        pass
    try:
        out["seed_vc_available"] = seed_vc.is_available(timeout=STATUS_PROBE_TIMEOUT)
    except Exception:
        pass
    return out


# Jobs that run on the LLM -- what "Force-stop LLM" cancels. TTS, export and
# archive jobs are left alone: the button must not end a render.
LLM_JOB_KINDS = {"extract", "reconsolidate", "chunk", "enhance", "enrich", "extend_directions",
                 "orphan_speakers", "resolve_speakers", "vocal_events"}


@app.post("/api/llm/force-stop")
def force_stop_llm():
    """STOP the text stages, now: cancel every running LLM job, make its
    in-flight and retrying calls give up (llm.abort_inflight -- they raise
    instead of retrying, so no stage mistakes the stop for a model that could
    not answer and writes a fallback), then recreate the audiobook's LLM
    workers -- ai-tts's llm-4070 and llm-r9700, both, since a stage spreads
    its calls over both. Before, it only killed the requests: the job retried
    into the restarting container and carried on once it was back. Safe
    because every stage is resumable: a unit stopped mid-flight has no
    completion marker and is picked up on the next run.

    It used to `podman restart` ai-stack's llama-cpp (model-router), which the
    app stopped using when the per-card workers replaced it -- so the button
    stopped nothing the pipeline was running, and STARTED the router if it was
    down. Recreate rather than restart: a restart reuses the old conmon/
    rootlessport, which is how a port went dead before (recreate_services).
    """
    cancelled = []
    for job_id in jobs.list_active():
        job = jobs.get(job_id)
        if job is not None and job.kind in LLM_JOB_KINDS:
            jobs.cancel(job_id)
            cancelled.append(job.kind)
    llm.abort_inflight()
    # Workers too, at the same time: a call they were answering would
    # otherwise run to its end there (minutes of a card nobody is waiting for).
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=1)
    remote = pool.submit(worker_setup.emergency_stop, "llm")
    pool.shutdown(wait=False)
    try:
        tts_mounts.recreate_services(tts_mounts.LLM_SERVICES)
    except (RuntimeError, ValueError) as e:
        raise HTTPException(500, str(e))
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Recreating the LLM containers timed out.")
    return {"restarted": tts_mounts.LLM_SERVICES, "cancelled": cancelled, "workers": remote.result()}


@app.post("/api/llm/start")
def start_llm():
    """Bring the audiobook's LLM workers up if they have been taken down.
    Both containers, whatever the LLM Setup says: a card switched off keeps
    its container (it holds no VRAM without a model) and is left out of
    endpoints.json instead, so the pool sends it nothing. Idempotent."""
    try:
        tts_mounts.start_services(tts_mounts.LLM_SERVICES)
    except (RuntimeError, ValueError) as e:
        raise HTTPException(500, str(e))
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Starting the LLM containers timed out.")
    return {"started": tts_mounts.LLM_SERVICES}


@app.post("/api/tts/force-stop")
def force_stop_tts():
    """Abort whatever's currently generating on the TTS/seed-vc side by
    restarting both containers outright -- same rationale and safety
    argument as force_stop_llm (resumability means a killed unit just gets
    redone on the next run, not lost). Restarting also clears any stuck
    in-flight seed-vc batch call, which is the slower/more failure-prone
    half of the voice pipeline in practice.
    """
    containers = _tts_containers()
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=1)
    remote = pool.submit(worker_setup.emergency_stop, "audio")    # workers' running audio servers too
    pool.shutdown(wait=False)
    try:
        for container in containers:
            tts_mounts.container_action("restart", container)
    except RuntimeError as e:
        raise HTTPException(500, f"Failed to restart TTS containers: {e}")
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Restarting TTS containers timed out after 60s.")
    return {"restarted": containers, "workers": remote.result()}


@app.post("/api/tts/start")
def start_tts():
    """Brings the audio servers up if they've been taken all the way down --
    same rationale as start_llm. With a project loaded, its backend's enabled
    cards (TTS Setup), the same as loading it does; without one, the Qwen
    pair. Through tts_mounts, so every compose profile is seen."""
    try:
        with _exclusive("start the audio servers"), _worker_push_lock:
            project = projects.active_project()
            if project is not None:
                audio_setup.apply_backend(project)
            else:
                tts_mounts.start_services(list(tts_mounts.COMPOSE_SERVICES))
    except tts_mounts.NoStackError as e:
        raise HTTPException(409, str(e))
    except RuntimeError as e:
        raise HTTPException(500, f"Failed to start the audio servers: {e}")
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Starting the audio servers timed out.")
    return {"started": _tts_containers()}


@app.post("/api/emergency-stop")
def emergency_stop():
    """Terminate the backend process outright -- the true last resort, for
    when the web backend itself (not just the LLM) is unresponsive.
    Equivalent to Ctrl+C, just reachable from the UI. The response races
    the process death, so the browser may see a dropped connection instead
    of a clean 200 -- that's expected.
    """
    import os
    import threading
    threading.Timer(0.2, lambda: os._exit(1)).start()  # brief delay so this response can actually be sent
    return {"stopping": True}


# -- job cancellation -----------------------------------------------------


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    if not jobs.cancel(job_id):
        raise HTTPException(404, "No such job.")
    return {"cancelling": job_id}


# -- stage 1: ingest -----------------------------------------------------


class LLMSetup(BaseModel):
    ctx_per_worker: int
    cards: dict


@app.get("/api/llm/setup")
def get_llm_setup():
    """The loaded project's LLM setup, each card's size and current use, and
    the coefficients the popup estimates VRAM with as the user types."""
    project = projects.active_project()
    try:
        described = llm_setup.describe(project)
    except (llm_setup.SetupError, OSError) as e:
        raise HTTPException(500, str(e))
    return {**described, "project": str(project) if project else None,
            "summary": llm_setup.summary(project)}


@app.post("/api/llm/setup")
def apply_llm_setup(req: LLMSetup):
    """Save this setup to the project, write the presets, recreate the
    containers whose preset changed, and load once per card to measure.
    Synchronous -- tens of seconds -- and refused while any job runs."""
    with _exclusive("change the LLM setup"), _worker_push_lock:
        project = projects.active_project()
        if project is None:
            raise HTTPException(400, "Load a project first -- the LLM setup is saved per project.")
        try:
            setup = llm_setup.validate(req.model_dump())
            result = llm_setup.apply(setup)
        except llm_setup.SetupError as e:
            raise HTTPException(400, str(e))
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            raise HTTPException(500, f"The presets were written but the containers did not restart: {e}")
        measured = {c["service"]: {k: c[k] for k in ("measured_mib", "estimate_mib", "error") if k in c}
                    for c in result["cards"] if c["enabled"]}
        projects.save(project, {"llm": {**setup, "measured": measured}})
        return {**result, "summary": llm_setup.summary(project)}


@app.post("/api/llm/setup/reset")
def reset_llm_setup():
    """Back to the ai-tts starting presets, for this project."""
    with _exclusive("reset the LLM setup"), _worker_push_lock:
        project = projects.active_project()
        if project is None:
            raise HTTPException(400, "No project loaded.")
        try:
            result = llm_setup.apply(None)
        except llm_setup.SetupError as e:
            raise HTTPException(400, str(e))
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            raise HTTPException(500, f"The starting presets were restored but the containers did not restart: {e}")
        projects.save(project, {"llm": {}})
        return {**result, "summary": llm_setup.summary(project)}


class AudioSetup(BaseModel):
    cards: dict
    direction_cfg: float | None = None    # Breeze only


def _audio_kind(kind: str) -> str:
    if kind not in audio_setup.KINDS:
        raise HTTPException(404, f"Unknown service {kind!r}.")
    return kind


@app.get("/api/audio/setup/{kind}")
def get_audio_setup(kind: str):
    """The loaded project's TTS or seed-vc setup, each card's size and use."""
    project = projects.active_project()
    described = audio_setup.describe(project, _audio_kind(kind))
    return {**described, "project": str(project) if project else None,
            "summary": audio_setup.summary(project, kind)}


def _save_audio(project, kind: str, setup: dict | None, measured: dict) -> None:
    """Replace one kind's section (and its cards' measurements) in the
    manifest's `audio`, keeping the other kind as it was."""
    audio = dict(projects.load(project).get("audio") or {})
    if setup is None:
        audio.pop(kind, None)
    else:
        audio[kind] = setup
    kept = {k: v for k, v in (audio.get("measured") or {}).items()
            if k not in {c["service"] for c in audio_setup.CARDS[kind]}}
    audio["measured"] = {**kept, **measured}
    projects.save(project, {"audio": audio})


@app.post("/api/audio/setup/{kind}")
def apply_audio_setup(kind: str, req: AudioSetup):
    """Save the setup to the project, start or stop the card's containers, and
    for TTS render one worst-case batch per card to measure it."""
    with _exclusive(f"change the {audio_setup.LABELS[_audio_kind(kind)]} setup"), _worker_push_lock:
        project = projects.active_project()
        if project is None:
            raise HTTPException(400, "Load a project first -- the setup is saved per project.")
        try:
            setup = audio_setup.validate(kind, req.model_dump(exclude_none=True))
            result = audio_setup.apply(project, kind, setup)
        except audio_setup.SetupError as e:
            raise HTTPException(400, str(e))
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            raise HTTPException(500, f"The setup was not applied: {e}")
        measured = {c["service"]: {k: c[k] for k in ("peak_mib", "estimate_mib", "lines", "lines_per_second", "error")
                                   if k in c}
                    for c in result["cards"] if c["enabled"] and ("peak_mib" in c or "error" in c)}
        _save_audio(project, kind, setup, measured)
        return {**result, "summary": audio_setup.summary(project, kind)}


@app.post("/api/audio/setup/{kind}/reset")
def reset_audio_setup(kind: str):
    """Back to every card on at today's batch size, for this project."""
    with _exclusive(f"reset the {audio_setup.LABELS[_audio_kind(kind)]} setup"), _worker_push_lock:
        project = projects.active_project()
        if project is None:
            raise HTTPException(400, "No project loaded.")
        try:
            result = audio_setup.apply(project, kind, None, measure=False)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            raise HTTPException(500, f"The setup was not reset: {e}")
        _save_audio(project, kind, None, {})
        return {**result, "summary": audio_setup.summary(project, kind)}


@app.get("/api/llm/presets")
def llm_presets():
    """Model presets the router exposes, with each one's real per-slot
    context (ctx-size / parallel) so the UI can show what actually matters."""
    return {"presets": llm.list_presets(), "default": llm.DEFAULT_MODEL}


@app.get("/api/volumes")
def list_volumes(name: str = None):
    """The books making up this project. One entry for a normal single-book
    project (synthesized, not stored -- see _read_volumes)."""
    if not name and not config.load().get("book_name"):
        return {"book_name": None, "volumes": []}
    name = _asked_book(name)
    return {"book_name": name, "volumes": _read_volumes(name)}


@app.get("/api/volumes/{volume}/impact")
def volume_impact(volume: int):
    """What removing or replacing this book would destroy -- the numbers the
    UI puts in front of the user before they confirm. Read-only."""
    name = config.book_name()
    volumes = _read_volumes(name)
    if not any((v.get("volume") or 1) == volume for v in volumes):
        raise HTTPException(404, f"This project has no book {volume}.")
    if len(volumes) < 2:
        raise HTTPException(400, "A project with a single book can't have it removed -- replace the file instead.")
    text = _book_text_path(name).read_text(encoding="utf-8")
    labels = series_migration.volume_labels(text, _read_chapters(name), volume)
    entry = next(v for v in volumes if (v.get("volume") or 1) == volume)
    return {"volume": volume, "title": entry.get("title"), "labels": labels,
            **series_migration.volume_impact(config.vault_path(), name, labels)}


@app.post("/api/volumes/{volume}/detect-chapters")
def detect_volume_chapters(volume: int, verify: bool = False, reasoning_effort: str = "low"):
    """Re-detect chapters for ONE book, leaving the others untouched.

    This is the mixed-source case: an epub with a clean native TOC sitting
    next to a pdf that needs the heading detector (or the fixed-size
    fallback). The whole-book /api/chapters/detect can't serve it -- it
    re-derives every boundary across the concatenated text, which would
    destroy the other books' labels -- so it refuses on a multi-volume
    project and this exists instead.

    Only this volume's chapter-keyed artifacts are dropped, since its
    chapter boundaries (and therefore its unit labels) are about to change.
    Every other book keeps its work.
    """
    name = config.book_name()
    volumes = _read_volumes(name)
    entry = next((v for v in volumes if (v.get("volume") or 1) == volume), None)
    if entry is None:
        raise HTTPException(404, f"This project has no book {volume}.")
    with _hold_book(name, "A job is running for this book -- wait for it to finish first."):
        text = _book_text_path(name).read_text(encoding="utf-8")
        all_chapters = _read_chapters(name)

        series_migration.backup_shared_files(config.vault_path(), name)
        old_labels = series_migration.volume_labels(text, all_chapters, volume)
        series_migration.delete_volume_artifacts(config.vault_path(), name, old_labels)

        piece = text[entry["char_start"]:entry["char_end"]]
        detected = chapters.build_chapters(piece) or chapters.detect_fixed_size_chapters(piece)
        issues = chapters.verify_with_llm(detected, reasoning_effort=reasoning_effort) if (verify and detected) else []

        kept = [c for c in all_chapters if (c.get("volume") or 1) != volume]
        rebased = _rebase_chapters(detected, entry["char_start"], volume, len(text))
        merged = character_modeling.carry_skips(all_chapters, sorted(kept + rebased, key=lambda c: c["start"]))
        fileio.atomic_write_text(_book_chapters_path(name), json.dumps(merged, indent=2))

        updated = [{**v, "chapter_start": rebased[0]["index"] if rebased and (v.get("volume") or 1) == volume else v.get("chapter_start"),
                    "chapter_end": rebased[-1]["index"] if rebased and (v.get("volume") or 1) == volume else v.get("chapter_end")}
                   for v in volumes]
        fileio.atomic_write_text(_book_volumes_path(name), json.dumps(updated, indent=2))

        return {"book_name": name, "volume": volume, "chapters": merged, "volumes": updated,
                "detected": len(detected), "dropped_chapters": len(old_labels), "issues": issues}


@app.delete("/api/volumes/{volume}")
def remove_volume(volume: int):
    """Remove one book from the project.

    Deletes only that book's chapter-keyed artifacts (chapter notes, scripts,
    narration manifests and audio). The shared cast is deliberately kept:
    characters.json, Characters/*.md, every voice clip and emotion pack stay
    exactly as they are, so a character who only appeared in the removed book
    keeps their generated voice and re-adding the book later costs no
    regeneration.
    """
    name = config.book_name()
    volumes = _read_volumes(name)
    if len(volumes) < 2:
        raise HTTPException(400, "A project needs at least one book -- can't remove the only one.")
    if not any((v.get("volume") or 1) == volume for v in volumes):
        raise HTTPException(404, f"This project has no book {volume}.")
    with _hold_book(name, "A job is running for this book -- wait for it to finish first."):
        series_migration.backup_shared_files(config.vault_path(), name)
        text = _book_text_path(name).read_text(encoding="utf-8")
        labels = series_migration.volume_labels(text, _read_chapters(name), volume)
        series_migration.delete_volume_artifacts(config.vault_path(), name, labels)

        keep = [v for v in volumes if (v.get("volume") or 1) != volume]
        texts = _volume_source_texts(name, keep)
        result = _apply_volume_change(name, keep, texts, drop_volume=volume)
        return {"book_name": name, "removed_volume": volume, "removed_chapters": len(labels), **result}


@app.post("/api/volumes/{volume}/replace")
def replace_volume(volume: int, file: UploadFile, title: str = Form(None)):
    """Swap one book's source file for a different one.

    The old book's chapters are gone, so its chapter-keyed artifacts are
    deleted rather than migrated -- the new file's chapters won't line up
    with them. The shared cast and voices are kept, exactly as for removal.
    """
    name = config.book_name()
    volumes = _read_volumes(name)
    if not any((v.get("volume") or 1) == volume for v in volumes):
        raise HTTPException(404, f"This project has no book {volume}.")
    with _hold_book(name, "A job is running for this book -- wait for it to finish first."):
        upload_dir = _book_dir(name) / "_uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        dest = upload_dir / Path(file.filename).name
        with dest.open("wb") as f:
            shutil.copyfileobj(file.file, f)
        new_text, native_chapters, watermark_lines = _convert_upload(dest)
        if not new_text.strip():
            raise HTTPException(400, f"{dest.name} converted to empty text.")
        _write_watermark_lines(name, watermark_lines, merge=True)

        series_migration.backup_shared_files(config.vault_path(), name)
        text = _book_text_path(name).read_text(encoding="utf-8")
        old_labels = series_migration.volume_labels(text, _read_chapters(name), volume)
        series_migration.delete_volume_artifacts(config.vault_path(), name, old_labels)

        # Detected over the new file alone, then rebased by _rebuild_book.
        detected = native_chapters if native_chapters is not None else (
            chapters.build_chapters(new_text) or chapters.detect_fixed_size_chapters(new_text))

        all_chapters = [c for c in _read_chapters(name) if (c.get("volume") or 1) != volume]
        all_chapters.extend({**c, "volume": volume} for c in detected)
        fileio.atomic_write_text(_book_chapters_path(name), json.dumps(all_chapters, indent=2))

        texts = []
        for v in volumes:
            if (v.get("volume") or 1) == volume:
                texts.append(new_text)
            else:
                texts.append(text[v["char_start"]:v["char_end"]])
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        updated = []
        for v in volumes:
            if (v.get("volume") or 1) != volume:
                updated.append(v)
                continue
            # char_start MUST become 0 for the replaced book: _rebuild_book
            # rebases each chapter as (start - char_start + offset), and this
            # book's chapters were just detected over the new file alone, so they
            # are already 0-based. Leaving the old char_start here would shift
            # every one of them by the length of everything that preceded it.
            updated.append({**v, "title": title or dest.stem, "source_file": dest.name,
                            "source_sha256": digest,
                            "char_start": 0, "char_end": len(new_text),
                            "ingested_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})

        result = _apply_volume_change(name, updated, texts)
        return {"book_name": name, "replaced_volume": volume,
                "removed_chapters": len(old_labels), "new_chapters": len(detected), **result}


@app.get("/api/book/status")
def book_status(name: str = None):
    """Resumability inventory for a book name -- if it already has data on
    disk (from a previous run), the UI shows this instead of silently
    overwriting or silently colliding (see PROJECT_PLAN.md's crash-recovery
    notes). Defaults to the currently-configured book if `name` is omitted.
    """
    name = name or config.load().get("book_name")
    if not name:
        return {"book_name": None, "has_text": False}
    # Asked BEFORE a book exists (a name collision check), so an unknown name
    # is an answer, not a 404 -- but a read that creates nothing (#57).
    _check_book_name(name)
    has_text = (_book_dir(name, create=False) / f"{name}.txt").is_file()
    has_chapters = (_book_dir(name, create=False) / f"{name}.chapters.json").is_file()
    result = {"book_name": name, "has_text": has_text, "has_chapters": has_chapters,
              "volumes": _read_volumes(name) if has_text else [],
              "phase_a": [], "phase_b": {"b1": "pending", "characters": []}, "phase_4": [], "characters_enriched": 0}

    if has_text and has_chapters:
        text = _book_text_path(name).read_text(encoding="utf-8")
        detected = _read_chapters(name)
        vault = config.vault_path()
        result["phase_a"] = character_modeling.phase_a_status(text, detected, vault, name)
        result["phase_b"] = character_modeling.phase_b_status(vault, name)
        result["cast_issues"] = character_modeling.cast_note_issues(vault, name)
        result["cast_orphans"] = character_modeling.orphan_pages(vault, name)
        result["phase_4"] = scene_chunking.phase_4_status(text, detected, vault, name)

    characters_path = _characters_path(name)
    if characters_path.is_file():
        cast = json.loads(characters_path.read_text(encoding="utf-8"))
        result["characters_enriched"] = sum(
            1 for c in cast if all(f in c for f in voice_enrichment.REQUIRED_FIELDS)
        )
        result["characters_total"] = len(cast)

    return result


@app.post("/api/ingest")
def ingest(file: UploadFile):
    """Save the uploaded file, convert it to plain text, and make it the
    active book (config.set_book). Native epub TOC detection runs here too
    (matching main.py's special-case) and, when it succeeds, chapters are
    returned immediately -- no separate /api/chapters/detect call needed
    for that case. Archives (.rar/.zip, possibly multiple books) and image
    ingestion aren't handled by this endpoint yet -- single documents only.
    """
    # .name strips any directory component -- an absolute or ../-laden client
    # filename must not escape upload_dir.
    filename = Path(file.filename or "").name
    if not filename:
        raise HTTPException(400, "The upload has no filename.")
    # Derived BEFORE the file is saved, because the book names its own folder
    # and the upload belongs inside it. Deriving it afterwards would mean
    # writing to one place and moving it to another.
    name = Path(filename).stem
    upload_dir = _book_dir(name) / "_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    dest = upload_dir / filename
    with dest.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    text, native_chapters, watermark_lines = _convert_upload(dest)

    fileio.atomic_write_text(_book_text_path(name), text)
    if native_chapters is not None:
        fileio.atomic_write_text(_book_chapters_path(name), json.dumps(native_chapters, indent=2))
    _write_watermark_lines(name, watermark_lines)

    config.set_book(name)
    return {
        "book_name": name,
        "word_count": len(text.split()),
        "chapters": native_chapters,  # non-null only for native-epub-TOC books
        "hygiene": _hygiene_report(name, text),
    }


class CrawlRequest(BaseModel):
    url: str = ""
    # The `checked` value a check for updates answered with: use what that check
    # fetched instead of crawling again. See _checked_fetch.
    checked: str = ""


class CrawlApplyRequest(CrawlRequest):
    # Append the genuinely-new chapters even though the upstream order moved.
    # Never the default: the alternative is purging and re-pulling, and only
    # the user can say which is cheaper for their book.
    ignore_reordering: bool = False


def _safe_book_name(title: str) -> str:
    """A crawled title as a directory name.

    An uploaded file already came through a filesystem, so `Path(f).stem` was
    safe by construction. A title off a web page has not: it can hold slashes,
    colons and control characters, and it names the book's folder inside the
    project.
    """
    cleaned = re.sub(r"[\x00-\x1f/\\:*?\"<>|]", " ", title or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".")
    if not cleaned:
        raise HTTPException(400, "The crawled book has no usable title.")
    return cleaned[:120]


def _checked_url(url: str) -> str:
    """Validate the address in the REQUEST, not inside the job.

    Handing a bad address to _start_job answers 200 with a job id and then
    fails in a background thread, so a plainly wrong URL comes back as a job
    failure instead of a refusal the form can show.
    """
    try:
        return crawler.normalize_url(url)
    except crawler.CrawlError as e:
        raise HTTPException(400, str(e))


def _project_or_400():
    project = projects.active_project()
    if project is None:
        raise HTTPException(400, "Load a project first -- a crawled book is stored inside one.")
    return project


def _crawl_settings() -> dict:
    project = projects.active_project()
    return (projects.load(project).get("crawl") or {}) if project is not None else {}


def _crawled_book_name() -> str:
    """The book this project actually holds.

    Not `config.book_name()`: creating a project leaves that naming the
    PREVIOUS project's book until something ingests, so trusting it here would
    lock and read the wrong book entirely.
    """
    project = _project_or_400()
    settings = projects.load(project)
    name = (settings.get("source") or {}).get("title") or ""
    if not name:
        raise HTTPException(400, "This project has no book yet -- ingest one first.")
    return name


def _crawl_lock_name() -> str:
    """The job-lock key for a crawl. Falls back to the project's own name so a
    project with no book yet still serialises against itself."""
    project = _project_or_400()
    settings = projects.load(project)
    return (settings.get("source") or {}).get("title") or settings.get("name") or project.name


def _record_crawl(url: str, meta: dict, artifact_name: str, chapter_count: int) -> None:
    projects.save(_project_or_400(), {"crawl": {
        "url": url,
        "title": meta.get("title") or "",
        "authors": meta.get("authors") or "",
        "chapters": chapter_count,
        "last_checked": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "artifact": artifact_name,
    }})


def _fetch(url: str, progress_callback, cancel_event) -> tuple:
    """(result, artifact, text, records, report) for one crawl.

    Always a full crawl: `--all` is the only mode that reliably produces an
    artifact, and it re-uses whatever is already downloaded, so this is cheap
    on every run after the first.
    """
    try:
        result = crawler.crawl(url, progress_callback=progress_callback,
                               cancelled=cancel_event.is_set if cancel_event is not None else None)
        artifact = crawler.read_artifact(result["artifact"])
    except crawler.CrawlCancelled:
        raise
    except crawler.CrawlError as e:
        raise HTTPException(400, str(e))
    text, records, report = crawler.assemble(artifact)
    if not records:
        raise HTTPException(400, "The crawl produced no chapters with any text in them.")
    return result, artifact, text, records, report


# project folder -> what its last check for updates fetched. In memory: after a
# restart the page's `checked` value matches nothing and the serial is crawled.
_checked_crawls: dict = {}


def _artifact_stamp(path: Path) -> tuple:
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size


def _remember_check(url: str, result: dict) -> str:
    """Keep hold of what a check fetched; the value the page sends back to use it."""
    token = uuid.uuid4().hex
    _checked_crawls[str(_project_or_400())] = {
        "token": token, "urls": {url, result["url"]}, "result": result,
        "stamp": _artifact_stamp(result["artifact"]),
    }
    return token


def _checked_fetch(token: str, url: str, progress_callback, cancel_event) -> tuple:
    """What _fetch returns, from the check the user is acting on when it is
    still there, else from a new crawl.

    Adding the 2 chapters a check had just found walked all 86 of the serial a
    second time (2026-12-28). It also means that what is added is what was
    shown, not whatever the site serves by then.

    The crawler keeps one artifact per novel and overwrites it, so a changed
    file is another crawl's and is not used.
    """
    found = _checked_crawls.get(str(_project_or_400()))
    if token and found and found["token"] == token and url in found["urls"]:
        result = found["result"]
        try:
            if _artifact_stamp(result["artifact"]) == found["stamp"]:
                artifact = crawler.read_artifact(result["artifact"])
                text, records, report = crawler.assemble(artifact)
                if records:
                    progress_callback({"message": "Using the chapters the check just fetched."})
                    return result, artifact, text, records, report
        except (OSError, crawler.CrawlError):
            pass                       # gone or unreadable: crawl again
    return _fetch(url, progress_callback, cancel_event)


def _store_artifact(name: str, source: Path) -> str:
    """Keep the crawl artifact beside the book, as a file ingest keeps its
    original upload -- so the project stays reproducible without the crawler's
    own global store."""
    upload_dir = _book_dir(name) / "_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    dest = upload_dir / source.name
    shutil.copy2(source, dest)
    return dest.name


def _recover_addresses(name: str, existing: list) -> list | None:
    """Addresses for a link import made before chapters recorded them, from the
    crawl the book was built from (still in its _uploads/), or None.

    In memory only. crawl_apply persists the result as part of the chapters it
    writes anyway -- after which the book is an ordinary link import and this
    is never needed again. That matters because a successful apply replaces the
    stored crawl with the new one, which no longer matches the old text.
    """
    artifact_name = _crawl_settings().get("artifact") or ""
    path = _book_dir(name) / "_uploads" / artifact_name
    if not artifact_name or not path.is_file():
        return None
    try:
        # The book's text was built with the extraction of its day, so the
        # proof that it matches its crawl has to rebuild that same text.
        crawled_text, records, _ = crawler.assemble(crawler.read_artifact(path), legacy=True)
        text = _book_text_path(name).read_text(encoding="utf-8")
    except Exception:
        return None
    return crawler.annotate_sources(text, existing, crawled_text, records)


def _require_chapter_addresses(name: str) -> list:
    """The book's chapters with their web addresses, or a 400.

    Called by the endpoints BEFORE their job starts, not only inside it: the
    check used to run after `_fetch`, so a book that could never be compared
    paid for a full crawl first (41 chapters for Zenith of Sorcery) and then
    failed in a background thread instead of answering the request.

    A link import made before per-chapter addresses existed (2026-09-09) has
    them recovered from its stored crawl -- see _recover_addresses. Only a book
    ingested from a file, or one whose text no longer matches its stored crawl,
    is refused.
    """
    existing = _read_chapters(name)
    if any(crawler.source_urls(c) for c in existing):
        return existing
    recovered = _recover_addresses(name, existing)
    if recovered is not None:
        return recovered
    raise HTTPException(
        400,
        "This book's chapters don't record their web addresses, and they can't be recovered: "
        "either it was ingested from a file, or its text no longer matches the crawl it was "
        "imported from. Updating works for books imported with 'Import from link'.",
    )


def _update_plan(name: str, crawled_text: str, records: list) -> dict:
    """What a fresh crawl would change about the book on disk."""
    existing_text = _book_text_path(name).read_text(encoding="utf-8")
    existing = _require_chapter_addresses(name)
    change = crawler.diff(existing, records)
    # New chapters open their own unit once the last one has work done, so
    # an append never reopens (and relabels) a finished unit.
    new_unit = crawler.last_unit_has_work(config.vault_path(), name, existing_text, existing)
    combined, merged, relabel = None, None, {}
    if change["new"] and not change["reordered"]:
        combined, merged = crawler.extend_book(existing_text, existing, crawled_text, change["new"],
                                               new_unit=new_unit)
        relabel = crawler.relabel_map(existing_text, existing, combined, merged)
    return {"change": change, "relabel": relabel, "combined": combined, "merged": merged,
            "existing_text": existing_text, "existing": existing, "new_unit": new_unit}


def _summarize(change: dict, relabel: dict) -> dict:
    return {
        "new": [{"index": c["index"], "heading": c["heading"], "word_count": c["word_count"]}
                for c in change["new"]],
        "edited": change["edited"],
        "reordered": change["reordered"],
        "removed": [{"index": c.get("index"), "heading": c.get("heading")} for c in change["removed"]],
        "relabel": relabel,
    }


@app.post("/api/ingest/url")
def ingest_url(req: CrawlRequest):
    """Import a book by its web address instead of a file.

    The crawler knows where every chapter starts, so this writes an
    authoritative chapters.json and there is no detection step at all -- the
    response carries the chapters the way the native-epub path does.
    """
    _project_or_400()
    url = (req.url or "").strip()
    if not url:
        raise HTTPException(400, "Paste the novel's page address.")
    if not crawler.available():
        raise HTTPException(
            400,
            "lightnovel-crawler isn't installed. Install it with "
            "`pip install --user lightnovel-crawler` and try again.",
        )
    url = _checked_url(url)

    def run(progress_callback, cancel_event):
        result, artifact, text, records, report = _fetch(url, progress_callback, cancel_event)
        meta = artifact["meta"]
        name = _safe_book_name(meta.get("title") or "")
        progress_callback({"message": f"{meta.get('title')} -- {len(records)} chapters, "
                                      f"{len(text.split()):,} words"})

        fileio.atomic_write_text(_book_text_path(name), text)
        fileio.atomic_write_text(_book_chapters_path(name), json.dumps(records, indent=2))
        stored = _store_artifact(name, result["artifact"])
        config.set_book(name)
        _record_crawl(result["url"], meta, stored, len(records))

        # Eagerly, so the ingest can SAY whether the book has cover art.
        # _ensure_cover would find it later anyway -- the artifact is a zip
        # holding cover.jpg, and export.extract_cover's "largest image named
        # cover" fallback pulls it out with no crawler-specific code -- but
        # only once someone opened the export panel, which is a long way from
        # here. Same destination and same metadata key as _ensure_cover, so
        # doing it twice is a no-op.
        #
        # Worth reporting explicitly because the crawler's own log actively
        # misleads here: it prints "N image(s) failed to download" when it
        # cannot RE-fetch a cover it already has, which reads like the book
        # arrived without one.
        cover = export.extract_cover(_book_dir(name) / "_uploads" / stored, _covers_dir(name) / "cover-v1")
        if cover is not None:
            export.write_metadata(_book_dir(name), name, 1, {"cover": cover.name})
            progress_callback({"message": f"Cover art imported ({cover.name})."})
        else:
            progress_callback({"message": "No cover art in this crawl -- "
                                          "you can upload one at the export step."})
        for entry in report["skipped"]:
            progress_callback({"message": f"WARNING: no text for chapter {entry['serial']} "
                                          f"({entry['title']}) -- left out."})
        for entry in report["flagged"]:
            progress_callback({"message": f"NOTE: the crawler flagged chapter {entry['serial']} "
                                          f"({entry['title']}) as incomplete; its text was used."})
        return {
            "book_name": name,
            "word_count": len(text.split()),
            "chapters": records,
            "hygiene": _hygiene_report(name, text),
            "skipped": report["skipped"],
            "flagged": report["flagged"],
            "cover": bool(cover),
            "title": meta.get("title") or "",
            "authors": meta.get("authors") or "",
            "url": result["url"],
        }

    return {"job_id": _start_job(run, _crawl_lock_name(), kind="crawl")}


@app.get("/api/crawl/source")
def crawl_source():
    """What the loaded project was crawled from, if anything."""
    settings = _crawl_settings()
    return {"configured": bool(settings.get("url")), **settings,
            "installed": crawler.available()}


@app.post("/api/crawl/check")
def crawl_check(req: CrawlRequest):
    """Look for new chapters. Writes nothing to the book.

    Deliberately split from applying: seeing that a serial has moved is not
    the same as choosing to pay for re-running the stages it touches.
    """
    name = _crawled_book_name()
    url = (req.url or "").strip() or _crawl_settings().get("url") or ""
    if not url:
        raise HTTPException(400, "This project has no source address recorded.")
    url = _checked_url(url)
    _require_chapter_addresses(name)   # before the crawl, not after it

    def run(progress_callback, cancel_event):
        result, artifact, text, records, report = _fetch(url, progress_callback, cancel_event)
        plan = _update_plan(name, text, records)
        _record_crawl(result["url"], artifact["meta"], _crawl_settings().get("artifact", ""),
                      len(records))
        summary = _summarize(plan["change"], plan["relabel"])
        if summary["reordered"]:
            progress_callback({"message": "The chapter order upstream no longer matches this book."})
        elif summary["new"]:
            progress_callback({"message": f"{len(summary['new'])} new chapter(s) available."})
        else:
            progress_callback({"message": "Up to date."})
        if summary["edited"]:
            progress_callback({"message": f"{len(summary['edited'])} chapter(s) edited upstream."})
        return {"book_name": name, "url": result["url"], "chapters": len(records), **summary,
                "checked": _remember_check(url, result),
                "flagged": report["flagged"], "skipped": report["skipped"]}

    return {"job_id": _start_job(run, name, kind="crawl_check")}


@app.post("/api/crawl/apply")
def crawl_apply(req: CrawlApplyRequest):
    """Append the new chapters to the book.

    Only ever appends. Existing offsets do not move, so everything already
    extracted, chunked and narrated stays valid -- and any unit the append
    re-labels is migrated with the same machinery a volume append uses, so
    nothing is left stranded under a name that no longer exists.
    """
    name = _crawled_book_name()
    url = (req.url or "").strip() or _crawl_settings().get("url") or ""
    if not url:
        raise HTTPException(400, "This project has no source address recorded.")
    url = _checked_url(url)
    _require_chapter_addresses(name)   # before the crawl, not after it

    def run(progress_callback, cancel_event):
        result, artifact, text, records, report = _checked_fetch(req.checked, url, progress_callback, cancel_event)
        plan = _update_plan(name, text, records)
        change, relabel = plan["change"], plan["relabel"]

        if change["reordered"] and not req.ignore_reordering:
            missing = ", ".join(str(c.get("heading")) for c in change["removed"][:5]) or "none"
            raise RuntimeError(
                "The chapters upstream are no longer in the order this book was built from "
                f"(missing here: {missing}). Choose whether to reconcile or to append only what "
                "is new."
            )
        if change["reordered"]:
            # Asked for explicitly: take only chapters this book has never
            # seen, in upstream order, and leave the existing book alone.
            known = {u for c in plan["existing"] for u in crawler.source_urls(c)}
            fresh = [r for r in records if r.get("source_url") not in known]
            if not fresh:
                return {"applied": 0, "message": "Nothing new to append."}
            combined, merged = crawler.extend_book(plan["existing_text"], plan["existing"], text, fresh,
                                                   new_unit=plan["new_unit"])
            relabel = crawler.relabel_map(plan["existing_text"], plan["existing"], combined, merged)
        else:
            if not change["new"]:
                _record_crawl(result["url"], artifact["meta"],
                              _crawl_settings().get("artifact", ""), len(records))
                return {"applied": 0, "message": "Up to date.", "edited": change["edited"]}
            combined, merged = plan["combined"], plan["merged"]

        renamed = 0
        if relabel:
            progress_callback({"message": f"Re-labelling {len(relabel)} unit(s) the new chapters "
                                          f"extend: {', '.join(f'{a} -> {b}' for a, b in relabel.items())}"})
            renamed = series_migration.apply_label_map(
                config.vault_path(), name, relabel, progress_callback).get("renamed", 0)

        # Text before chapters: a chapter record pointing past EOF would make
        # Phase A read a short span and hash the wrong thing.
        fileio.atomic_write_text(_book_text_path(name), combined)
        fileio.atomic_write_text(_book_chapters_path(name), json.dumps(merged, indent=2))
        volumes_path = _book_volumes_path(name)
        if volumes_path.is_file():
            # Only when it already exists: a single-volume project stays
            # byte-identical on disk, per _read_volumes.
            volumes = _read_volumes(name)
            volumes[-1]["char_end"] = len(combined)
            volumes[-1]["chapter_end"] = merged[-1]["index"]
            volumes[-1]["word_count"] = len(combined[volumes[-1]["char_start"]:].split())
            fileio.atomic_write_text(volumes_path, json.dumps(volumes, indent=2))

        added = len(merged) - len(plan["existing"])
        _store_artifact(name, result["artifact"])
        _record_crawl(result["url"], artifact["meta"], result["artifact"].name, len(records))
        progress_callback({"message": f"Added {added} chapter(s)."})
        return {"applied": added, "renamed": renamed, "relabel": relabel,
                "edited": change["edited"], "chapters": len(merged),
                "word_count": len(combined.split()), "flagged": report["flagged"]}

    return {"job_id": _start_job(run, name, kind="crawl_apply")}


@app.post("/api/crawl/chapter/{index}/refresh")
def crawl_refresh_chapter(index: int, req: CrawlRequest):
    """Pull the upstream version of ONE chapter that the author has edited.

    The cheap half of "the source changed". Everything after the chapter
    shifts, but nothing after it is rewritten -- and a unit is resumable on the
    hash of its text CONTENT, not its position -- so exactly one unit re-runs.

    Only ever the chapter at this permalink. If it no longer exists upstream,
    that is a reordering, which is a question for the user rather than an edit
    to apply.
    """
    name = _crawled_book_name()
    url = (req.url or "").strip() or _crawl_settings().get("url") or ""
    if not url:
        raise HTTPException(400, "This project has no source address recorded.")
    url = _checked_url(url)

    def run(progress_callback, cancel_event):
        result, artifact, text, records, report = _checked_fetch(req.checked, url, progress_callback, cancel_event)
        existing_text = _book_text_path(name).read_text(encoding="utf-8")
        existing = _read_chapters(name)
        chapter = next((c for c in existing if c.get("index") == index), None)
        if chapter is None:
            raise RuntimeError(f"This book has no chapter {index}.")
        record = next((r for r in records if r.get("source_url")
                       and r["source_url"] == chapter.get("source_url")), None)
        if record is None and chapter.get("source_urls"):
            raise RuntimeError(
                f"{chapter.get('heading')} is only part of an upstream chapter (or spans several) -- "
                "its boundaries came from heading detection at import, not from the crawl -- so "
                "replacing it with one upstream chapter would duplicate text. Use 'Check for "
                "updates' instead."
            )
        if record is None:
            raise RuntimeError(
                f"{chapter.get('heading')} is no longer at the address it was imported from. "
                "Run 'Check for updates' -- the chapters upstream have moved."
            )
        if record["source_hash"] == chapter.get("source_hash"):
            return {"changed": False, "index": index, "message": "That chapter is already current."}

        new_text, new_chapters = crawler.replace_chapter(
            existing_text, existing, index, text, record)
        # A longer or shorter chapter can push a unit across the extraction
        # minimum, which renames it -- the same hazard an append has.
        relabel = crawler.relabel_map(existing_text, existing, new_text, new_chapters)
        renamed = 0
        if relabel:
            progress_callback({"message": "Re-labelling: "
                                          + ", ".join(f"{a} -> {b}" for a, b in relabel.items())})
            renamed = series_migration.apply_label_map(
                config.vault_path(), name, relabel, progress_callback).get("renamed", 0)

        fileio.atomic_write_text(_book_text_path(name), new_text)
        fileio.atomic_write_text(_book_chapters_path(name), json.dumps(new_chapters, indent=2))
        volumes_path = _book_volumes_path(name)
        if volumes_path.is_file():
            volumes = _read_volumes(name)
            volumes[-1]["char_end"] = len(new_text)
            fileio.atomic_write_text(volumes_path, json.dumps(volumes, indent=2))

        progress_callback({"message": f"Updated {record['heading']}."})
        return {"changed": True, "index": index, "heading": record["heading"],
                "renamed": renamed, "relabel": relabel,
                "word_count": len(new_text.split()), "chapters": len(new_chapters)}

    return {"job_id": _start_job(run, name, kind="crawl_chapter")}


def _volume_source_texts(name: str, volumes: list) -> list:
    """Each volume's own text, sliced out of the combined book text by its
    recorded char range. Removing or replacing a book means rebuilding the
    combined text from these pieces, so every later volume's offsets shift --
    which is harmless, because Phase A/chunking resumability hashes a unit's
    text CONTENT (text[start:end]), not its position. Rebase correctly and
    untouched books stay "done"."""
    text = _book_text_path(name).read_text(encoding="utf-8")
    return [text[v["char_start"]:v["char_end"]] for v in volumes]


def _rebuild_book(name: str, volumes: list, texts: list, chapters_by_volume: dict) -> tuple:
    """Reassemble text + chapters from per-volume pieces, renumbering the
    volumes consecutively from 1 and rebasing every chapter offset.

    Returns (combined_text, merged_chapters, rebuilt_volumes, renumbering)
    where `renumbering` is {old_volume: new_volume} for any book that moved.
    """
    combined, merged, rebuilt, renumbering = "", [], [], {}
    for new_no, (vol, piece) in enumerate(zip(volumes, texts), start=1):
        old_no = vol.get("volume")
        body = piece.lstrip("\n") if combined else piece
        offset = len(combined) + (2 if combined else 0)
        if combined:
            combined += "\n\n"
        combined += body
        if old_no != new_no:
            renumbering[old_no] = new_no
        # The chapters were found in `piece`; the newlines stripped off its
        # front move every one of them back by that much (issue #73).
        shift = offset - vol["char_start"] - (len(piece) - len(body))
        for chapter in chapters_by_volume.get(old_no, []):
            merged.append({
                **chapter,
                "start": max(chapter["start"] + shift, offset),
                "end": max(chapter["end"] + shift, offset),
                "volume": new_no,
            })
        rebuilt.append({**vol, "volume": new_no, "char_start": offset, "char_end": offset + len(body),
                        "word_count": len(body.split())})
    # Clamp the final chapter, which may have run past its volume's recorded
    # end into back matter (real: chapter 27 ends 19k chars before EOF).
    for chapter in merged:
        chapter["end"] = min(chapter["end"], len(combined))
    return combined, merged, rebuilt, renumbering


def _apply_volume_change(name: str, volumes: list, texts: list, drop_volume: int = None,
                         progress_callback=None) -> dict:
    """Shared tail of remove/replace: rebuild the book, renumber any books
    that shifted (renaming their artifacts), and write text/chapters/volumes.
    """
    vault = config.vault_path()
    all_chapters = _read_chapters(name)
    chapters_by_volume = {}
    for chapter in all_chapters:
        chapters_by_volume.setdefault(chapter.get("volume") or 1, []).append(chapter)

    combined, merged, rebuilt, renumbering = _rebuild_book(name, volumes, texts, chapters_by_volume)

    # Renumber surviving books' labels (B3 -> B2 ...). Descending so a
    # lower-numbered target is always freed before something moves into it;
    # apply_label_map also two-phases internally when maps overlap.
    old_text = _book_text_path(name).read_text(encoding="utf-8")
    old_chapters = all_chapters
    renamed = 0
    for old_no in sorted(renumbering, reverse=False):
        labels = series_migration.volume_labels(old_text, old_chapters, old_no)
        label_map = series_migration.renumber_label_map(labels, renumbering[old_no])
        renamed += series_migration.apply_label_map(vault, name, label_map, progress_callback).get("renamed", 0)

    fileio.atomic_write_text(_book_text_path(name), combined)
    fileio.atomic_write_text(_book_chapters_path(name), json.dumps(merged, indent=2))
    fileio.atomic_write_text(_book_volumes_path(name), json.dumps(rebuilt, indent=2))
    return {"volumes": rebuilt, "chapters": merged, "renumbered": renumbering, "renamed": renamed}


@app.post("/api/ingest/append")
def append_volume(file: UploadFile, title: str = Form(None)):
    """Add another book to the CURRENT project, as extra chapters.

    The project stays one `book_name`, so the cast, every voice, every
    emotion pack and the seed registry are shared with no re-keying at all.
    The books are told apart only by each chapter's `volume` tag and the
    "B<n> " label prefix -- which is what export will later split on.

    Deliberately does NOT call config.set_book: `book_name` keys the vault
    directory, every voice_paths path, the TTS registry names and the job
    lock, so changing it here would orphan the entire project.
    """
    name = config.book_name()
    existing_text_path = _book_text_path(name)
    if not existing_text_path.is_file():
        raise HTTPException(400, "The current project has no text yet -- ingest a book before adding another.")
    if not _book_chapters_path(name).is_file():
        raise HTTPException(400, "Detect chapters for the current book before adding another one.")
    with _hold_book(name, "A job is running for this book -- wait for it to finish before adding another book."):
        existing_text = existing_text_path.read_text(encoding="utf-8")
        existing_chapters = _read_chapters(name)
        volumes = _read_volumes(name)

        # A previous append that wrote the text but died before the chapters/
        # volumes writes would otherwise be compounded by this one.
        if _book_volumes_path(name).is_file() and volumes and volumes[-1].get("char_end") != len(existing_text):
            raise HTTPException(
                409,
                "A previous append looks interrupted (the recorded volume range doesn't match the book text). "
                "Restore from the .pre-series-backup files or re-detect chapters before trying again.",
            )

        upload_dir = _book_dir(name) / "_uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        dest = upload_dir / Path(file.filename).name  # same traversal guard as /api/ingest
        with dest.open("wb") as f:
            shutil.copyfileobj(file.file, f)

        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if any(v.get("source_sha256") == digest for v in volumes):
            raise HTTPException(409, f"{dest.name} has already been added to this project.")

        new_text, native_chapters, watermark_lines = _convert_upload(dest)
        if not new_text.strip():
            raise HTTPException(400, f"{dest.name} converted to empty text.")
        _write_watermark_lines(name, watermark_lines, merge=True)

        # First append only: volume 1's artifacts are still on bare labels, so
        # rename them to "B1 …" before anything starts producing "B2 …".
        migration = {"renamed": 0}
        if len(volumes) == 1 and not _book_volumes_path(name).is_file():
            migration = series_migration.apply_migration(
                config.vault_path(), name, existing_text, existing_chapters,
            )

        # Never rstrip/normalize existing_text: shortening it would move the
        # last chapter's span and needlessly invalidate that unit's hash marker.
        new_body = new_text.lstrip("\n")
        combined = existing_text + "\n\n" + new_body
        offset = len(combined) - len(new_body)
        # Chapters are detected on new_text, before the strip, so they move back by
        # what it removed -- or every heading starts that many characters in (#73).
        shift = offset - (len(new_text) - len(new_body))

        # Detected over the NEW text alone -- running detection across the
        # combined text would re-derive volume 1's boundaries from scratch and
        # destroy every existing label.
        if native_chapters is not None:
            detected = native_chapters
        else:
            detected = chapters.build_chapters(new_text) or chapters.detect_fixed_size_chapters(new_text)

        volume_no = max((v.get("volume") or 0) for v in volumes) + 1
        new_chapters = _rebase_chapters(detected, shift, volume_no, len(combined), floor=offset)
        # Backfill volume 1 explicitly now that the project is a series.
        merged_chapters = [{**c, "volume": c.get("volume") or 1} for c in existing_chapters] + new_chapters

        volumes[-1]["char_end"] = len(existing_text)
        volumes.append({
            "volume": volume_no,
            "title": title or dest.stem,
            "source_file": dest.name,
            "source_sha256": digest,
            "char_start": offset,
            "char_end": len(combined),
            "chapter_start": new_chapters[0]["index"] if new_chapters else None,
            "chapter_end": new_chapters[-1]["index"] if new_chapters else None,
            "word_count": len(new_body.split()),
            "ingested_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })

        # Text first: chapters referencing offsets past EOF would make Phase A
        # read short spans and compute the wrong hashes.
        fileio.atomic_write_text(existing_text_path, combined)
        fileio.atomic_write_text(_book_chapters_path(name), json.dumps(merged_chapters, indent=2))
        fileio.atomic_write_text(_book_volumes_path(name), json.dumps(volumes, indent=2))

        return {
            "book_name": name,
            "volume": volume_no,
            "title": volumes[-1]["title"],
            "word_count_added": volumes[-1]["word_count"],
            "word_count_total": len(combined.split()),
            "chapters": merged_chapters,
            "volumes": volumes,
            "migration": migration,
        }


# -- stage 2: chapters -----------------------------------------------------


@app.get("/api/chapters")
def get_chapters():
    """Already-detected chapters for the current book, if any -- lets the
    UI restore the chapters table on page load without re-running
    detection (which /api/chapters/detect doing that on every load would
    needlessly repeat, and would re-trigger the LLM verify pass too).
    Found live: after a reload, "Cook the book" correctly resumed its job,
    but the chapters table came back empty since nothing repopulated it,
    which in turn left "Run scene chunking" disabled since that check
    looks at the chapters table's own DOM state.
    """
    name = config.book_name()
    if not name:
        return {"chapters": None}
    path = _book_chapters_path(name)
    if not path.is_file():
        return {"chapters": None}
    return {"chapters": json.loads(path.read_text(encoding="utf-8"))}


class SkipChaptersRequest(BaseModel):
    # Every chapter to skip, as [volume, index] pairs -- the whole set, not a
    # change, so a repeated or reordered request lands in the same state.
    skipped: list[tuple[int, int]]


@app.post("/api/chapters/skip")
def skip_chapters(req: SkipChaptersRequest):
    """Leave out chapters the reader has already read or heard elsewhere.

    A skipped chapter stays in the book text and in chapters.json; it simply
    forms no work unit, so no later step sees it. Reversible: work done on a
    unit before it was hidden stays on disk under its label and is picked up
    again when the chapter is included. Only a unit that MIXED kept and
    skipped chapters is re-cut, and that re-cut unit is reported as needing
    its steps run again.
    """
    name = config.book_name()
    with _hold_book(name, "A job is running for this book -- wait for it to finish first."):
        current = _read_chapters(name)
        known = {(c.get("volume") or 1, c["index"]) for c in current}
        unknown = [list(k) for k in req.skipped if tuple(k) not in known]
        if unknown:
            raise HTTPException(400, f"This book has no chapter {unknown[0][1]} in book {unknown[0][0]}.")
        if len(set(map(tuple, req.skipped))) >= len(current):
            raise HTTPException(400, "Keep at least one chapter.")

        text = _book_text_path(name).read_text(encoding="utf-8")
        updated = character_modeling.with_skipped(current, req.skipped)
        before = {u["label"] for u in character_modeling.merge_short_chapters(current, text=text)}
        after = [u["label"] for u in character_modeling.merge_short_chapters(updated, text=text)]
        fileio.atomic_write_text(_book_chapters_path(name), json.dumps(updated, indent=2))
        return {
            "chapters": updated,
            "skipped": sum(1 for c in updated if character_modeling.is_skipped(c)),
            "units": len(after),
            "new_units": [lbl for lbl in after if lbl not in before],
            "hidden_units": sorted(before - set(after)),
        }


@app.post("/api/chapters/detect")
def detect_chapters(verify: bool = False, reasoning_effort: str = "low"):
    projects.record_stage(projects.active_project(), "verify",
                          reasoning_effort=reasoning_effort if verify else None)
    name = config.book_name()

    # Detection runs over the WHOLE book text and replaces chapters.json
    # wholesale. On a multi-volume project that would re-derive every
    # boundary from scratch, drop every `volume` tag and renumber
    # everything -- silently orphaning every "B<n> "-labelled chapter
    # folder, script, manifest and chapters_present reference on disk.
    if len(_read_volumes(name)) > 1:
        raise HTTPException(
            409,
            "This project contains more than one book, so re-detecting across all of them would "
            "destroy the per-book chapter labels. Use the 'Detect chapters' button on an individual "
            "book instead -- it re-detects just that book and leaves the others untouched.",
        )

    text = _book_text_path(name).read_text(encoding="utf-8")

    detected = chapters.build_chapters(text)
    if not detected:
        detected = chapters.detect_fixed_size_chapters(text)
    if _book_chapters_path(name).is_file():
        detected = character_modeling.carry_skips(_read_chapters(name), detected)
    fileio.atomic_write_text(_book_chapters_path(name), json.dumps(detected, indent=2))

    issues = []
    if verify and detected:
        issues = chapters.verify_with_llm(detected, reasoning_effort=reasoning_effort)

    return {"chapters": detected, "issues": issues}


# -- stage 3: characters (Phase A + B) -----------------------------------------------------


class ExtractRequest(BaseModel):
    force: bool = False  # Start Fresh -- see character_modeling.run_phase_b's `force` param
    # Which llama.cpp preset Phase A extraction runs on. None = the configured
    # default. Exposed because the choice is a real correctness lever, not just
    # a speed one: a preset's per-slot context (ctx-size / parallel) decides
    # whether a long extraction unit fits at all.
    model: str | None = None
    # "low" (thinking on) or "none" (thinking off) -- see the web UI's per-step
    # toggle and scene_chunking.run_chunk's docstring for why this is exposed
    # at all: "low" isn't actually a reliably-low ceiling on this server.
    reasoning_effort: str = "low"


@app.post("/api/characters/extract")
def extract_characters(req: ExtractRequest = ExtractRequest()):
    name = config.book_name()
    projects.record_stage(projects.active_project(), "cook",
                          model=req.model, reasoning_effort=req.reasoning_effort)
    text = _book_text_path(name).read_text(encoding="utf-8")
    detected = _read_chapters(name)
    vault = config.vault_path()

    workers = None
    if req.model:
        match = next((p for p in llm.list_presets() if p["id"] == req.model), None)
        if match is None:
            raise HTTPException(400, f"Unknown model preset {req.model!r}.")
        workers = match["parallel"]

    def run(progress_callback, cancel_event):
        if req.model:
            progress_callback({"message": f"Phase A on preset {req.model!r} ({workers} worker(s)), "
                                        f"thinking={req.reasoning_effort!r}."})
        character_modeling.run_phase_a(
            text, detected, name, vault, progress_callback=progress_callback,
            skip_existing=not req.force, cancel_event=cancel_event, reasoning_effort=req.reasoning_effort,
            model=req.model, workers=workers,
        )
        result = character_modeling.run_phase_b(
            vault, name, progress_callback=progress_callback,
            skip_existing=not req.force, force=req.force, cancel_event=cancel_event,
            reasoning_effort=req.reasoning_effort,
        )
        _narrator_step(name, text, detected, progress_callback, cancel_event, req.reasoning_effort, req.model, workers)
        return result

    job_id = _start_job(run, name, kind="extract")
    return {"job_id": job_id}


def _narrator_step(name, text, detected, progress_callback, cancel_event, reasoning_effort, model=None, workers=None):
    """The extraction job's last step when the Narrator is treated as a
    character (narrator_analysis). Never fatal: Phase B's cast is already
    written, and a narrator reading that failed is simply read next time."""
    path = _characters_path(name)
    if (cancel_event is not None and cancel_event.is_set()) or not path.is_file():
        return
    if not narrator_analysis.enabled(json.loads(path.read_text(encoding="utf-8"))):
        return
    try:
        narrator_analysis.analyse(path, config.vault_path(), name, text, detected, progress_callback=progress_callback,
                                  cancel_event=cancel_event, reasoning_effort=reasoning_effort, model=model,
                                  workers=workers)
    except Exception as e:
        errlog.record("narrator", "narrator analysis failed", exc=e)
        progress_callback({"message": f"Narrator: the analysis failed ({e!r}); the cast is kept. Analyse now "
                                      f"(Narrator card) tries again."})


# -- the Narrator treated as a character (lib/narrator_analysis.py) ------------

def _narrator_inputs():
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run Extract characters first.")
    return name, path, _book_text_path(name).read_text(encoding="utf-8"), _read_chapters(name)


@app.get("/api/narrator")
def narrator_status():
    name, path, text, detected = _narrator_inputs()
    characters = json.loads(path.read_text(encoding="utf-8"))
    return narrator_analysis.status(config.vault_path(), name, text, detected, characters)


class NarratorToggle(BaseModel):
    on: bool


@app.post("/api/narrator/toggle")
def narrator_toggle(req: NarratorToggle):
    """"Treat as a character", on the Narrator's own entry: off by default,
    and off is exactly the old behaviour."""
    name, path, _, _ = _narrator_inputs()
    _refuse_while_cast_rewritten(name)
    with fileio.path_lock(path):
        characters = json.loads(path.read_text(encoding="utf-8"))
        characters, _ = character_modeling.ensure_narrator(characters)
        narrator_analysis.narrator_entry(characters)[narrator_analysis.TOGGLE] = req.on
        fileio.atomic_write_text(path, json.dumps(characters, indent=2, ensure_ascii=False))
    return narrator_status()


@app.post("/api/narrator/analyse")
def narrator_analyse(reasoning_effort: str = "low"):
    """Analyse now: the narrator step on its own, without an extraction."""
    name, path, text, detected = _narrator_inputs()
    if not narrator_analysis.enabled(json.loads(path.read_text(encoding="utf-8"))):
        raise HTTPException(409, "Turn on \"Treat as a character\" on the Narrator card first.")

    def run(progress_callback, cancel_event):
        return narrator_analysis.analyse(path, config.vault_path(), name, text, detected,
                                         progress_callback=progress_callback, cancel_event=cancel_event,
                                         reasoning_effort=reasoning_effort)

    return {"job_id": _start_job(run, name, kind="narrator")}


@app.post("/api/narrator/directions")
def narrator_directions(reasoning_effort: str = "low"):
    """The narrator-directions pass: `direction` on NARRATOR lines only, for
    the chapters directed before the current narration. Their narrator lines
    re-render (Breeze); nothing else changes."""
    name, path, text, detected = _narrator_inputs()
    characters = json.loads(path.read_text(encoding="utf-8"))
    if not narrator_analysis.enabled(characters):
        raise HTTPException(409, "Turn on \"Treat as a character\" on the Narrator card first.")
    if not narrator_analysis.read(config.vault_path(), name)["profile"]:
        raise HTTPException(409, "No narrator analysis yet -- Analyse now first.")

    def run(progress_callback, cancel_event):
        return narrator_analysis.direct_narration(config.vault_path(), name, text, detected, characters,
                                                  progress_callback=progress_callback, cancel_event=cancel_event,
                                                  reasoning_effort=reasoning_effort)

    return {"job_id": _start_job(run, name, kind="narrator_directions")}


# Below this, "words per extracted character" is flagged as suspiciously low
# -- i.e. an implausible number of characters for the book's length. Real
# books vary a lot (an ensemble epic has more named characters per word
# than a two-hander), so this is a directional heads-up, not a hard rule --
# confirmed directly as a real, needed signal: a 108k-word test book with
# real extraction bugs (walk-on figures extracted as "Unknown", see
# PROJECT_PLAN.md) produced 111 "characters" -- under 1,000 words each.
WORDS_PER_CHARACTER_WARNING_THRESHOLD = 1500


def _is_thin_character(c: dict) -> bool:
    """A character with essentially no identifying information -- no real
    voice_description, at most their own name as an "alias", seen in at
    most one chapter. A high count of these is the same signal as a low
    words-per-character ratio, just visible per-entry instead of in
    aggregate -- either can catch the same kind of extraction-quality
    problem (e.g. the "Unknown"-flood bug this was built to catch).
    """
    has_description = bool(c.get("voice_description")) and c["voice_description"] != "unknown"
    return not has_description and len(c.get("aliases") or []) <= 1 and len(c.get("chapters_present") or []) <= 1


def _character_stats(characters: list, book_name: str) -> dict:
    text_path = _book_text_path(book_name)
    word_count = len(text_path.read_text(encoding="utf-8").split()) if text_path.is_file() else None
    # Main cast only. A supporting character (voice_mode "archetype") is thin
    # by definition -- it was demoted for appearing too little -- so counting
    # it turned an expected outcome of tiering into a "suspicious cast"
    # warning (43 of Zenith's 84 walk-ons). Before tiering every character
    # counts, which is when this catches an extraction flooded with
    # "Unknown" stand-ins.
    thin_indices = [i for i, c in enumerate(characters)
                    if c.get("voice_mode") != "archetype" and _is_thin_character(c)]
    thin = len(thin_indices)
    words_per_character = round(word_count / len(characters)) if word_count and characters else None
    disagreements = [
        {
            "index": i, "name": c.get("name"),
            "age_disagreement": bool(c.get("age_disagreement")), "age_values": c.get("age_values") or [],
            "sex_disagreement": bool(c.get("sex_disagreement")), "sex_values": c.get("sex_values") or [],
        }
        for i, c in enumerate(characters)
        if c.get("age_disagreement") or c.get("sex_disagreement")
    ]
    return {
        "total": len(characters),
        "thin": thin,
        "thin_indices": thin_indices,     # positions in characters.json, for a per-character filter
        "word_count": word_count,
        "words_per_character": words_per_character,
        "low_words_per_character": words_per_character is not None and words_per_character < WORDS_PER_CHARACTER_WARNING_THRESHOLD,
        "disagreements": disagreements,
    }


@app.get("/api/characters")
def get_characters():
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        return {"characters": [], "stats": _character_stats([], name)}
    with fileio.path_lock(path):
        characters = json.loads(path.read_text(encoding="utf-8"))
        # Self-healing, not a one-time migration: catches both a book cooked
        # before the narrator was seeded by default and, harmlessly, every
        # book cooked after (already-present check makes this a no-op then).
        characters, inserted = character_modeling.ensure_narrator(characters)
        if inserted:
            fileio.atomic_write_text(path, json.dumps(characters, indent=2, ensure_ascii=False))
    _voice_transfer_retry_state(name, characters)
    stats = _character_stats(characters, name)
    # Enriched from an age/sex the identity no longer has: Enrich redoes them.
    stats["stale_enrichment"] = [i for i, c in enumerate(characters) if voice_enrichment.enriched_age_is_stale(c)]
    # Breeze: no design, one older than the current version, or cast from an
    # identity that has changed since -- Enrich (in a Breeze project) casts them.
    stats["breeze_to_cast"] = [i for i, c in enumerate(characters) if breeze_casting.needs_cast(c)]
    stats["breeze_design_version"] = breeze_casting.CURRENT_VERSION
    return {"characters": characters, "stats": stats}


@app.get("/api/voice-samples/audio")
def voice_samples_audio(character: str, emotion: str):
    book = config.book_name()
    category = voice_paths.GENERIC_VOICES if character in generic_cast.ARCHETYPES else voice_paths.MAIN_CHARACTERS
    path = voice_paths.resolve_clip_path(book, category, character, emotion)
    if path is None:
        raise HTTPException(404, "No sample for that character/emotion.")
    # no-store: a regenerated clip reuses the exact same URL (character+
    # emotion, nothing else varies it), and FileResponse sets no
    # Cache-Control by default -- found live serving a stale clip after
    # regeneration, since browsers heuristically cache an unmarked response
    # and <audio> elements can reuse an already-loaded resource for an
    # unchanged src without even issuing a new request.
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "no-store"})


# -- stage 5: neutral voice generation -----------------------------------------------------


@app.get("/api/voices/neutral/status")
def neutral_voice_status():
    """Per-character generation status for the whole current cast, in the
    same order as GET /api/characters -- a plain list, not a name-keyed
    dict, since character names aren't unique (see the merge/PATCH index-
    identity fix elsewhere in this file) and a dict would silently
    collapse duplicates.
    """
    book = config.book_name()
    path = _characters_path(book)
    if not path.is_file():
        return {"statuses": []}
    characters = json.loads(path.read_text(encoding="utf-8"))
    return {"statuses": [voice_generation.neutral_voice_status(book, voice_paths.MAIN_CHARACTERS, c) for c in characters]}


class NeutralVoiceGenerateRequest(BaseModel):
    index: int  # position in characters.json -- see neutral_voice_status's docstring for why not name
    text: str | None = None
    seed: int | None = None
    temperature: float | None = None   # Qwen
    cfg_scale: float | None = None     # Breeze
    instruct: str | None = None


@app.post("/api/voices/neutral/generate")
def generate_neutral_voice_endpoint(req: NeutralVoiceGenerateRequest):
    """Generate (or regenerate) one character's neutral voice clip as a
    background job -- reuses the existing job/SSE machinery (not a bare
    synchronous call) since a VoiceDesign call plus waiting out the LLM's
    idle timer can plausibly clear a minute. The same per-book job lock
    that already prevents two pipeline jobs racing on this book's files
    also closes the only real race here: two concurrent "first generation"
    requests both trying to assign the next available voice_seed.

    The seed persist at the end re-reads characters.json fresh via
    characters_store.patch_character rather than writing back the
    `all_characters` snapshot captured at request time -- a job can run for
    a while, and writing back a stale snapshot would silently revert any
    PATCH/merge made in the meantime (found live: a 74-character batch
    generation held the loop open for minutes, reverting every Step 2 edit
    made during that window).
    """
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    all_characters = json.loads(path.read_text(encoding="utf-8"))
    if not (0 <= req.index < len(all_characters)):
        raise HTTPException(404, f"No character at index {req.index}.")
    character = all_characters[req.index]
    character_name = character["name"]  # captured at request time, used as the staleness guard below

    def run(progress_callback, cancel_event):
        params = dict(text=req.text, temperature=req.temperature, cfg_scale=req.cfg_scale,
                      instruct=req.instruct, progress_callback=progress_callback, cancel_event=cancel_event)
        if req.seed is not None:
            # Explicit human choice -- one attempt, no automatic
            # substitution even if the acoustic gate flags it.
            metadata = voice_generation.generate_neutral_voice(
                character, all_characters, book_name=name, seed=req.seed, **params)
        else:
            # No explicit seed -- try the character's current/resolved seed
            # first, then let the acoustic gate retry with fresh random
            # seeds on an implausible result (generation is deterministic,
            # so retrying with the SAME seed would just reproduce the same
            # wrong result -- the same bug class found on the generic
            # archetype pool).
            metadata = voice_generation.generate_with_retries(character, all_characters, book_name=name, **params)
        if metadata["seed_changed"]:
            voice_generation.persist_seed(path, req.index, character_name, metadata["seed"], progress_callback)
        return metadata

    undo.name_step(f"Generate {character_name}'s voice")
    job_id = _start_job(run, name, kind="voice_gen")
    return {"job_id": job_id}


@app.post("/api/voices/neutral/upload")
def upload_neutral_voice_endpoint(
    index: int = Form(...), reference_text: str = Form(...), seed: int = Form(None),
    file: UploadFile = File(...),
):
    """Use an uploaded audio file as a character's neutral voice instead of
    generating one -- a real recording, or a clip already processed
    externally (e.g. formant-shifted with praat-parselmouth). Background
    job like a normal generation, since the ffmpeg conversion + TTS
    registration round trip aren't instant. `reference_text` is the exact
    transcript of what's said in the clip -- cloning conditions on it, so
    it's required, not optional like a design_voice call's text default.
    """
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    all_characters = json.loads(path.read_text(encoding="utf-8"))
    if not (0 <= index < len(all_characters)):
        raise HTTPException(404, f"No character at index {index}.")
    character = all_characters[index]
    character_name = character["name"]

    upload_dir = config.output_dir() / "_uploads" / "voices"
    upload_dir.mkdir(parents=True, exist_ok=True)
    scratch_path = upload_dir / f"{uuid.uuid4()}{Path(file.filename or '').suffix}"
    with scratch_path.open("wb") as f:
        shutil.copyfileobj(file.file, f)

    def run(progress_callback, cancel_event):
        try:
            metadata = voice_generation.upload_neutral_voice(
                character, all_characters, book_name=name, source_path=scratch_path, reference_text=reference_text,
                seed=seed, progress_callback=progress_callback,
            )
        finally:
            scratch_path.unlink(missing_ok=True)
        if metadata["seed_changed"]:
            voice_generation.persist_seed(path, index, character_name, metadata["seed"], progress_callback)
        return metadata

    undo.name_step(f"Upload {character_name}'s voice")
    job_id = _start_job(run, name, kind="voice_gen")
    return {"job_id": job_id}


@app.post("/api/voices/neutral/generate-all")
def generate_all_neutral_voices_endpoint():
    """Generate every character's neutral clip that doesn't have one yet, in
    one background job -- same job/SSE machinery as a single generation,
    kept a distinct `kind` so a reconnecting client can tell a batch run
    apart from a single-character one. Existing clips are left alone; use
    the per-character Regenerate for an intentional redo.
    """
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")

    def run(progress_callback, cancel_event):
        return voice_generation.generate_all_neutral_voices(
            path, book_name=name, progress_callback=progress_callback, cancel_event=cancel_event,
        )

    job_id = _start_job(run, name, kind="voice_gen_batch")
    return {"job_id": job_id}


class SimilarityCheckRequest(BaseModel):
    threshold: float | None = None


@app.post("/api/voices/neutral/similarity")
def check_neutral_voice_similarity(req: SimilarityCheckRequest):
    """Pairwise CAMPPlus similarity across every main-cast character with a
    generated neutral clip, also compared against the 13 generic archetype
    voices (so a main-cast character's individual voice colliding with a
    shared archetype voice gets caught too, not just main-cast-vs-main-cast
    collisions) -- fast enough (a handful of small embeddings, not a TTS
    call) to run synchronously rather than through the job system, and it's
    read-only so it can't race with anything the per-book job lock guards.
    502 if seed-vc isn't up (COMPOSE_PROFILES=vc, not always running) -- in a
    Breeze project the Breeze server does this instead.
    """
    book = config.book_name()
    path = _characters_path(book)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    archetype_names = [voice_paths.registry_name(book, voice_paths.GENERIC_VOICES, name, "neutral") for name in generic_cast.ARCHETYPES]
    try:
        return voice_generation.check_cast_similarity(
            book, characters, threshold=req.threshold, extra_names=archetype_names,
        )
    except (seed_vc.SeedVCError, tts.TTSError) as e:   # TTSError: a Breeze project's server
        raise HTTPException(502, str(e))


@app.get("/api/voices/neutral/audio")
def neutral_voice_audio(character: str):
    """Serve a generated neutral clip. Keyed by name, not index -- the
    underlying TTS voice registry is itself name-keyed (an external-system
    constraint, not something introduced here), so two characters sharing
    a literal name would already collide there before reaching this
    endpoint. Same path-traversal posture as /api/voice-samples/audio:
    character is a user-controlled query param.
    """
    book = config.book_name()
    category = voice_paths.GENERIC_VOICES if character in generic_cast.ARCHETYPES else voice_paths.MAIN_CHARACTERS
    path = voice_generation.resolve_neutral_clip_path(book, category, character)
    if path is None:
        raise HTTPException(404, "No neutral clip for that character.")
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "no-store"})  # see voice_samples_audio's comment on why


# -- per-voice volume (lib/voice_gain.py) --------------------------------------------------------

def _voice_folder(character: str) -> str:
    """The registry folder of a character's (or archetype's) voice in the
    active backend's tree: `<book>/<category>/<name>`."""
    book = config.book_name()
    category = voice_paths.GENERIC_VOICES if character in generic_cast.ARCHETYPES else voice_paths.MAIN_CHARACTERS
    path = voice_generation.resolve_neutral_clip_path(book, category, character)
    if path is None:
        raise HTTPException(404, f"{character} has no voice yet.")
    try:
        return Path(path).resolve().parent.relative_to(voice_paths.root().resolve()).as_posix()
    except ValueError:
        return f"{book}/{category}/{character}"


@app.get("/api/voices/gains")
def voice_gains():
    """Every voice's volume in the loaded project's backend, by character name
    (this book's voices only)."""
    book = config.book_name() or ""
    gains = {folder.rsplit("/", 1)[-1]: db for folder, db in voice_gain.load().items()
             if folder.startswith(f"{book}/")}
    return {"gains": gains, "min_db": voice_gain.MIN_DB, "max_db": voice_gain.MAX_DB, "step_db": voice_gain.STEP_DB}


class VoiceGainReq(BaseModel):
    character: str
    gain_db: float


@app.post("/api/voices/gain")
def set_voice_gain(req: VoiceGainReq):
    """Store one voice's volume. Rendered clips are untouched; a chapter takes
    it the next time it is assembled (a narration run rebuilds the chapters it
    changes -- narration._built_from)."""
    project = projects.active_project()
    if project is None:
        raise HTTPException(400, "Load a project first -- volumes are saved per project.")
    try:
        gain = voice_gain.set_gain(project, audio_backend.active(project), _voice_folder(req.character), req.gain_db)
    except voice_gain.GainError as e:
        raise HTTPException(400, str(e))
    undo.name_step(f"Change {req.character}'s volume", joins=True)
    return {"character": req.character, "gain_db": gain}


@app.get("/api/voices/gain/preview")
def preview_voice_gain(character: str, gain_db: float = 0.0):
    """The character's clip levelled as a chapter will level it at this gain
    -- the same levelling every other voice gets, so two previews compare."""
    import tempfile
    from starlette.background import BackgroundTask
    if not voice_gain.MIN_DB <= gain_db <= voice_gain.MAX_DB:
        raise HTTPException(400, "Gain out of range.")
    book = config.book_name()
    category = voice_paths.GENERIC_VOICES if character in generic_cast.ARCHETYPES else voice_paths.MAIN_CHARACTERS
    path = voice_generation.resolve_neutral_clip_path(book, category, character)
    if path is None:
        raise HTTPException(404, f"{character} has no voice yet.")
    out = Path(tempfile.mkdtemp(prefix="gain-preview-")) / "preview.wav"
    try:
        audio_mastering.normalize_loudness(Path(path), out, target_mean_db=audio_mastering.TARGET_MEAN_DB + gain_db)
    except (subprocess.CalledProcessError, RuntimeError) as e:
        raise HTTPException(500, f"Could not level the clip: {e}")
    return FileResponse(out, media_type="audio/wav", headers={"Cache-Control": "no-store"},
                        background=BackgroundTask(shutil.rmtree, out.parent, ignore_errors=True))


# -- voice pack import -------------------------------------------------------------------------


def _resolve_pack_root(raw: str = None) -> Path:
    """Where to look for voice packs.

    This machine's OWN voices root is always allowed. It is configuration, not
    a user-supplied path, and every other voice endpoint already reads and
    writes under it unconditionally -- gating it behind the browse allowlist
    refused the common case (adopting a pack already on this machine) unless
    the user had listed the TTS voices directory in AUDIOBOOK_ALLOWED_ROOTS,
    which nothing tells them to do. Found immediately on the first real import.

    Anything else is a genuine browse target and goes through
    access.check_path, the same gate as the settings paths.
    """
    if not raw:
        return voice_paths.root()
    root = voice_paths.root().resolve()
    try:
        resolved = Path(raw).expanduser().resolve()
    except OSError:
        resolved = Path(raw).expanduser()
    if resolved == root or root in resolved.parents:
        return resolved
    try:
        return Path(access.check_path(raw, "pack folder"))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/voices/packs/available")
def available_voice_packs(path: str = None):
    """Voice packs this character could adopt.

    With no `path`, the packs in THIS book's folder that no current cast
    member owns -- which is where a rename leaves its orphan, and the
    overwhelmingly common case. With `path`, the packs under another
    project's voices root instead.

    `path` is validated with access.check_path, the same allowlist that
    guards PATCH /api/config. The app has no authentication of its own, so a
    browse endpoint must reuse that gate rather than invent a second, weaker
    one -- an unvalidated directory parameter here would let any caller
    enumerate the filesystem.
    """
    name = config.book_name()
    if path:
        root = _resolve_pack_root(path)
        if not root.is_dir():
            raise HTTPException(400, f"{root} is not a directory.")
        packs = [pk for book in sorted(p.name for p in root.iterdir() if p.is_dir())
                 for pk in voice_packs.packs_in(root, book, voice_paths.MAIN_CHARACTERS)]
        return {"scope": "browse", "root": str(root), "packs": packs}

    characters_path = _characters_path(name)
    characters = json.loads(characters_path.read_text(encoding="utf-8")) if characters_path.is_file() else []
    return {"scope": "book", "root": str(voice_paths.root()),
            "packs": voice_packs.unused_in(name, characters)}


class ImportPackRequest(BaseModel):
    index: int              # the destination character, in characters.json order
    root: str | None = None  # source voices root; defaults to this machine's
    book: str
    category: str = voice_paths.MAIN_CHARACTERS
    name: str               # the source pack's folder name


@app.post("/api/voices/packs/import")
def import_voice_pack_endpoint(req: ImportPackRequest):
    """Adopt an existing pack as this character's voice -- both the neutral
    anchor and the whole emotion pack, in one step.

    A background job: it is 16 TTS registration round trips, and the failure
    that matters (a clip copied but never registered) is exactly what a
    half-finished foreground request would leave behind.
    """
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    all_characters = json.loads(path.read_text(encoding="utf-8"))
    if not (0 <= req.index < len(all_characters)):
        raise HTTPException(404, f"No character at index {req.index}.")
    character = all_characters[req.index]
    character_name = character["name"]

    root = _resolve_pack_root(req.root)

    def run(progress_callback, cancel_event):
        result = voice_packs.import_pack(
            root, req.book, req.category, req.name,
            name, voice_paths.MAIN_CHARACTERS, character_name,
            character=character, progress_callback=progress_callback,
        )
        # The seed travels with the voice, so the character's own record has to
        # follow it -- otherwise a later Regenerate draws a different identity
        # and the character changes voice mid-book with nothing reporting it.
        if result.get("seed") is not None and result["seed"] != character.get("voice_seed"):
            characters_store.patch_character(
                path, req.index, character_name, {"voice_seed": result["seed"]}, progress_callback,
            )
        return result

    job_id = _start_job(run, name, kind="voice_import")
    return {"job_id": job_id}


@app.get("/api/voices/pool-source")
def pool_source(path: str):
    """What shared voice material a picked folder actually holds.

    The pickers hand back a folder; an import needs a (voices root, book
    folder) pair. Resolving that here rather than in the browser is not a
    tidiness preference -- the first version split the path in JavaScript,
    guessed one level too high, and the import then reported success having
    copied nothing.

    Accepts either a project (whose clips are in `<project>/<backend>/voices`,
    or `<project>/voices` before the backend split) or a voices root directly,
    so neither choice is wrong. The active backend's tree is tried first: a
    Qwen pack is not a Breeze voice, and the reverse.
    """
    try:
        base = Path(_resolve_pack_root(path))
    except HTTPException:
        raise
    candidates = [projects.voices_dir(base, audio_backend.active()), base / projects.VOICES_DIR, base]
    for root in candidates:
        if not root.is_dir():
            continue
        books = []
        try:
            entries = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
        for book in entries:
            counts = {c: len([d for d in (book / c).iterdir() if d.is_dir()])
                      for c in voice_packs.POOL_CATEGORIES if (book / c).is_dir()}
            characters = (book / voice_paths.MAIN_CHARACTERS)
            n_chars = len([d for d in characters.iterdir() if d.is_dir()]) if characters.is_dir() else 0
            if counts or n_chars:
                books.append({"book": book.name, "counts": counts, "characters": n_chars})
        if books:
            return {"root": str(root), "books": books}
    raise HTTPException(400, f"No voice packs under {base}. Pick a project, or the voices "
                             f"folder of one.")


class ImportPoolRequest(BaseModel):
    root: str | None = None
    book: str
    # Which halves of the shared pool to take. None = both, which is what the
    # archetype button sends; the emotion-pool button sends just its own, so
    # a book that only wants the conversion sources does not also inherit 13
    # archetype voices it may tier differently.
    categories: list[str] | None = None


@app.post("/api/voices/archetypes/import-pool")
def import_archetype_pool_endpoint(req: ImportPoolRequest):
    """Import another project's whole generic-cast pool -- every archetype
    voice and both shared emotion-reference sets -- so a new book skips
    archetype generation entirely. Archetypes are duplicated per book by an
    explicit earlier decision (voice_paths.py), so this is a real copy under
    the new book's name, not a reference to the old one.
    """
    name = config.book_name()
    root = _resolve_pack_root(req.root)
    if req.book == name and str(root) == str(voice_paths.root()):
        raise HTTPException(400, "That is this book's own pool -- pick another project to import from.")

    categories = req.categories
    if categories:
        unknown = [c for c in categories if c not in voice_packs.POOL_CATEGORIES]
        if unknown:
            raise HTTPException(400, f"Not a shared pool: {', '.join(unknown)}. "
                                     f"Expected one of {', '.join(voice_packs.POOL_CATEGORIES)}.")

    if not (root / req.book).is_dir():
        raise HTTPException(400, f"{root / req.book} does not exist. `root` is the VOICES root "
                                 f"-- inside a project that is <project>/voices.")

    def run(progress_callback, cancel_event):
        return voice_packs.import_pool(root, req.book, name, categories=categories,
                                       progress_callback=progress_callback, cancel_event=cancel_event)

    job_id = _start_job(run, name, kind="voice_import")
    return {"job_id": job_id}


# -- stage 5b: shared generic emotion pool -----------------------------------------------------


@app.get("/api/voices/pool/status")
def emotion_pool_taxonomy_status():
    """Read-only: which of the 15 generic (identity, emotion) clips exist
    for the current book. Distinct from /api/emotion-pack/pool-status
    (stage 5c's own precondition check, filesystem-driven off actual
    filenames) -- this one is driven by the fixed taxonomy so the UI can
    render one card per generateable pair, including ones that don't exist
    on disk yet.
    """
    return generic_pool.pool_status(config.book_name())


@app.get("/api/voices/pool/clips")
def emotion_pool_clips():
    book = config.book_name()
    return {"clips": [
        generic_pool.pool_clip_status(book, identity, emotion)
        for identity in generic_pool.GENERIC_IDENTITIES
        for emotion in generic_pool.EMOTIONS
    ]}


class PoolClipGenerateRequest(BaseModel):
    identity: str
    emotion: str
    text: str | None = None
    seed: int | None = None
    temperature: float | None = None
    instruct: str | None = None


@app.post("/api/voices/pool/generate")
def generate_pool_clip_endpoint(req: PoolClipGenerateRequest):
    """Generate (or regenerate) one generic pool clip, for the current
    book, as a background job."""
    if req.identity not in generic_pool.GENERIC_IDENTITIES:
        raise HTTPException(404, f"Unknown identity {req.identity!r}.")
    if req.emotion not in generic_pool.EMOTIONS:
        raise HTTPException(404, f"Unknown emotion {req.emotion!r}.")
    name = config.book_name()

    def run(progress_callback, cancel_event):
        return generic_pool.generate_pool_clip(
            name, req.identity, req.emotion, text=req.text, seed=req.seed, temperature=req.temperature,
            instruct=req.instruct, progress_callback=progress_callback, cancel_event=cancel_event,
        )

    job_id = _start_job(run, name, kind="pool_clip")
    return {"job_id": job_id}


@app.post("/api/voices/pool/generate-all")
def generate_all_pool_clips_endpoint():
    name = config.book_name()

    def run(progress_callback, cancel_event):
        return generic_pool.generate_all_missing_pool_clips(name, progress_callback=progress_callback, cancel_event=cancel_event)

    job_id = _start_job(run, name, kind="pool_clip_batch")
    return {"job_id": job_id}


@app.get("/api/voices/pool/audio")
def pool_clip_audio(identity: str, emotion: str):
    path = generic_pool.resolve_pool_clip_path(config.book_name(), identity, emotion)
    if path is None:
        raise HTTPException(404, "No clip for that identity/emotion.")
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "no-store"})  # see voice_samples_audio's comment on why


# -- stage 5c: seed_vc emotion-pack conversion -----------------------------------------------------


@app.get("/api/emotion-pack/pool-status")
def emotion_pool_status():
    """Read-only: is the current book's Generic Male/Female performance
    pool complete? Feeds a precondition banner in the seed_vc panel.
    """
    return emotion_conversion.pool_status(config.book_name())


@app.get("/api/emotion-pack/status")
def emotion_pack_status_endpoint():
    """Per-character emotion-pack status for the whole current cast, same
    order/shape convention as GET /api/voices/neutral/status.
    """
    book = config.book_name()
    path = _characters_path(book)
    if not path.is_file():
        return {"statuses": []}
    characters = json.loads(path.read_text(encoding="utf-8"))
    # `defaults` so the UI can show what a pack-level generate will actually
    # use instead of keeping its own copy of the constants, which is how a
    # frontend ends up displaying values the backend stopped using.
    # `f0_available` reports whether the seed-vc container was started with
    # SEEDVC_ENABLE_F0=1 -- without it the F0 parameters are rejected, and
    # the UI should say so rather than offer a control that 400s.
    try:
        f0_available = bool(seed_vc.health().get("f0_enabled"))
    except Exception:
        f0_available = None
    return {
        "statuses": [emotion_conversion.emotion_pack_status(book, voice_paths.MAIN_CHARACTERS, c["name"]) for c in characters],
        "defaults": {"v1": emotion_conversion.V1_DEFAULTS, "v2": emotion_conversion.V2_DEFAULTS},
        "f0_available": f0_available,
    }


class EmotionPackGenerateRequest(BaseModel):
    index: int
    force: bool = False  # bypass the "already fully generated, skipping" resumability check -- for an intentional full regenerate, not just filling gaps


@app.post("/api/emotion-pack/generate")
def generate_emotion_pack_endpoint(req: EmotionPackGenerateRequest):
    """Generate (or repair) one character's 16-emotion pack as a background
    job -- a seed-vc batch conversion call can take minutes, same reasoning
    as the neutral-voice generate endpoint for going through jobs/SSE
    instead of a bare synchronous call.
    """
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    all_characters = json.loads(path.read_text(encoding="utf-8"))
    if not (0 <= req.index < len(all_characters)):
        raise HTTPException(404, f"No character at index {req.index}.")
    character = all_characters[req.index]

    pool_info = emotion_conversion.pool_status(name)
    if not pool_info["ready"]:
        raise HTTPException(400, f"{name}'s shared emotion pool isn't complete -- generate it first (Voice tab).")

    def run(progress_callback, cancel_event):
        # Runs in the job's background thread -- a raised HTTPException here
        # would never reach the client as an HTTP response, only jobs.py's
        # generic except-and-record-as-failed path. Let seed_vc.SeedVCError/
        # ValueError propagate naturally; the SSE "done" event's status
        # already carries the failure to the UI (see attachNeutralVoiceJob).
        return emotion_conversion.generate_emotion_pack(character, book_name=name, force=req.force, progress_callback=progress_callback, cancel_event=cancel_event)

    job_id = _start_job(run, name, kind="emotion_pack")
    return {"job_id": job_id}


class EmotionClipGenerateRequest(BaseModel):
    index: int  # position in characters.json -- see neutral_voice_status's docstring for why not name
    emotion: str
    version: str = "v1"
    diffusion_steps: int | None = None
    similarity_cfg_rate: float | None = None
    intelligibility_cfg_rate: float | None = None
    inference_cfg_rate: float | None = None
    convert_style: bool | None = None
    length_adjust: float | None = None
    # v1 only. f0_condition is what carries the source performance's pitch
    # contour through conversion; auto_f0_adjust then pins the result to the
    # target's register. See lib/emotion_conversion.V1_DEFAULTS for the
    # measurements behind the defaults, and seed_VC.md 9.11.
    f0_condition: bool | None = None
    auto_f0_adjust: bool | None = None
    pitch_shift: float | None = None


@app.post("/api/emotion-pack/generate-clip")
def regenerate_emotion_clip_endpoint(req: EmotionClipGenerateRequest):
    """Regenerate one (character, emotion) clip with user-tunable seed-vc
    parameters as a background job -- the per-emotion counterpart to
    /api/emotion-pack/generate, which always does all 15 at once with
    fixed defaults. See emotion_conversion.regenerate_emotion_clip's
    docstring for why each emotion can independently pick v1 or v2.
    """
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    all_characters = json.loads(path.read_text(encoding="utf-8"))
    if not (0 <= req.index < len(all_characters)):
        raise HTTPException(404, f"No character at index {req.index}.")
    character = all_characters[req.index]

    def run(progress_callback, cancel_event):
        return emotion_conversion.regenerate_emotion_clip(
            character, req.emotion, book_name=name, version=req.version, diffusion_steps=req.diffusion_steps,
            similarity_cfg_rate=req.similarity_cfg_rate, intelligibility_cfg_rate=req.intelligibility_cfg_rate,
            inference_cfg_rate=req.inference_cfg_rate, convert_style=req.convert_style,
            length_adjust=req.length_adjust, f0_condition=req.f0_condition,
            auto_f0_adjust=req.auto_f0_adjust, pitch_shift=req.pitch_shift,
            progress_callback=progress_callback, cancel_event=cancel_event,
        )

    job_id = _start_job(run, name, kind="emotion_pack_clip")
    return {"job_id": job_id}


@app.post("/api/emotion-pack/generate-all")
def generate_all_emotion_packs_endpoint():
    """Generate every character's emotion pack that doesn't have one yet,
    in one background job -- mirrors /api/voices/neutral/generate-all.
    """
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")

    pool_info = emotion_conversion.pool_status(name)
    if not pool_info["ready"]:
        raise HTTPException(400, f"{name}'s shared emotion pool isn't complete -- generate it first (Voice tab).")
    if not seed_vc.is_available():
        raise HTTPException(502, "seed-vc server isn't reachable -- start it first.")

    def run(progress_callback, cancel_event):
        return emotion_conversion.generate_all_emotion_packs(path, book_name=name, progress_callback=progress_callback, cancel_event=cancel_event)

    job_id = _start_job(run, name, kind="emotion_pack_batch")
    return {"job_id": job_id}


class ConsistencyCheckRequest(BaseModel):
    index: int
    threshold: float | None = None


@app.post("/api/emotion-pack/check-consistency")
def check_emotion_pack_consistency(req: ConsistencyCheckRequest):
    """Pairwise similarity across one character's own emotion-pack clips --
    fast enough (a handful of small embeddings, not a TTS call) to run
    synchronously rather than through the job system, same reasoning as
    /api/voices/neutral/similarity.
    """
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    all_characters = json.loads(path.read_text(encoding="utf-8"))
    if not (0 <= req.index < len(all_characters)):
        raise HTTPException(404, f"No character at index {req.index}.")
    character_name = all_characters[req.index]["name"]
    try:
        return emotion_conversion.check_character_emotion_consistency(name, voice_paths.MAIN_CHARACTERS, character_name, threshold=req.threshold)
    except seed_vc.SeedVCError as e:
        raise HTTPException(502, str(e))


# -- stage 6: recording booth (final chapter narration) -----------------------------------------------------


@app.get("/api/narration/status")
def narration_status():
    """Per-chapter narration status for the whole book -- same shape
    convention as GET /api/book/status's phase_a/phase_4 lists.
    """
    name = config.book_name()
    if not (_book_text_path(name).is_file() and _book_chapters_path(name).is_file()):
        return {"chapters": []}
    text = _book_text_path(name).read_text(encoding="utf-8")
    detected = _read_chapters(name)
    path = _characters_path(name)
    characters = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    vault = config.vault_path()
    # Pronoun / bare-title labels ("SHE", "SIR"): no fallback voice may be
    # minted for them, only the Speakers tab's per-line second pass can place
    # them -- the booth says so instead of offering an auto-assign that finds
    # nothing to do.
    return {"chapters": narration.book_narration_status(text, detected, characters, vault, name),
            "generic_labels": sorted(speaker_matching.GENERIC_ALIASES)}


class NarrationGenerateRequest(BaseModel):
    label: str


@app.get("/api/chunking/script")
def chunking_script(label: str):
    """One unit's chunked script, for spot-checking in the UI rather than
    opening the JSON on disk. Read-only.

    `lines` is the chunker's file as it is; rewrites never touch it. What is
    NARRATED is that file with the accepted rewrites (and, on Breeze, the
    vocal events) applied -- `narrated`, one text per line, and `stale`, the
    lines whose accepted edit no longer applies. The dialog showed only the
    file, so a rewritten chapter looked untouched (2026-10-10)."""
    name = config.book_name()
    path = scene_chunking.resolve_script_path(config.vault_path(), name, label)
    if path is None:
        raise HTTPException(404, f"No script on disk for chapter {label!r}.")
    try:
        lines = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        raise HTTPException(400, f"Couldn't read {path.name}: {e}")
    speakers = {}
    for line in lines:
        speakers[line.get("speaker")] = speakers.get(line.get("speaker"), 0) + 1
    narrated, rewritten, stale, cuts = None, None, [], None
    try:
        flat = narration._read_script(config.vault_path(), name, label)
        if len(flat) == len(lines):          # a rewrite never adds or drops a line
            narrated = [str(l.get("text") or "") for l in flat]
            # Before the vocal events (Breeze), so the view can tell a
            # rewrite's words from an event's.
            rewritten = narrated
            if audio_backend.active() == "breeze":
                base = vocal_events.base_lines(config.vault_path(), name, label)
                rewritten = [str(l.get("text") or "") for l in base] if len(base) == len(lines) else narrated
        stale = narration.stale_patch_entries(config.vault_path(), name, label)
    except Exception:
        pass                                 # not narratable yet: the file is all there is
    if narrated is not None:
        try:
            path = _characters_path(name)
            characters = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
            cuts = narration.clip_cuts(name, label, flat, characters)
        except Exception:
            cuts = None                      # the cut marks are a view aid, never a reason to fail
    return {"label": label, "line_count": len(lines), "lines": lines, "narrated": narrated,
            "rewritten": rewritten, "cuts": cuts, "stale": stale,
            "speakers": sorted(speakers.items(), key=lambda kv: -kv[1])}


class ChapterResetRequest(BaseModel):
    label: str


@app.post("/api/chunking/reset-chapter")
def reset_chapter_chunking_endpoint(req: ChapterResetRequest):
    """Re-chunk ONE unit, leaving the rest of the book's work alone -- for
    when a single chapter came out badly and wants a retry (e.g. with
    thinking enabled) rather than a whole-book redo."""
    name = config.book_name()
    with _hold_book(name, "A job is running for this book -- wait for it to finish first."):
        undo.name_step(f"Reset the script of chapter {req.label}")
        result = scene_chunking.reset_chapter_chunking(config.vault_path(), name, req.label)
        if not result["removed"]:
            raise HTTPException(404, f"Nothing on disk for chapter {req.label!r}.")
        return result


class ChapterAcceptRequest(BaseModel):
    label: str
    accepted: bool = True


@app.get("/api/narration/doubled")
def narration_doubled(label: str):
    """Flag rendered chunks that appear to say their text twice.

    On demand rather than part of GET /api/narration/status, because it
    decodes every short clip in the chapter -- fine for a button, far too
    slow for a panel that loads on every visit (the status endpoint was
    already reworked once for exactly that reason).

    Report only: this never regenerates anything. The rule is validated
    against a single confirmed positive, so acting on it automatically
    would risk paying for false positives invisibly. See lib/audio_qc.py.
    """
    book = config.book_name()
    vault = config.vault_path()
    path = _characters_path(book)
    characters = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    try:
        lines = narration._read_script(vault, book, label)
    except narration.ChapterNotReadyError as e:
        raise HTTPException(400, str(e))
    # The active backend's registry: asking qwen3-tts directly 502'd every
    # Breeze project, whose Qwen servers are stopped (and whose voices are
    # read from the Breeze tree on disk anyway).
    try:
        registered = narration._registered_voices()
    except tts.TTSError as e:
        raise HTTPException(502, str(e))

    units = narration.resolve_chapter_units(book, label, lines, characters, registered)["units"]
    # Resolved by content hash, not by position: clip files are named for the
    # index a unit had when it was rendered, and any change to the unit list
    # renumbers everything after it. Pairing a clip with the wrong text made
    # normal clips read as doubled -- see narration.rendered_clip_paths.
    clips = narration.rendered_clip_paths(vault, book, label, units)

    flagged = audio_qc.find_doubled(units, clips.get)
    checked = sum(1 for u in units
                  if len(u["text"]) <= audio_qc.MAX_CHARS_CHECKED and u["index"] in clips)
    return {"label": label, "checked": checked, "total_units": len(units), "flagged": flagged}


@app.post("/api/narration/accept-chapter")
def accept_chapter(req: ChapterAcceptRequest):
    """Mark a chapter finished-as-is so "Generate all" stops retrying it.

    For chunks that provably cannot be narrated -- this book's back matter
    is five bare URLs that hit the runaway cap on every seed -- leaving the
    chapter "partial" forever means every whole-book run pays for them again.
    """
    name = config.book_name()
    undo.name_step(f"Mark chapter {req.label} {'finished' if req.accepted else 'not finished'}")
    accepted = narration.set_accepted(config.vault_path(), name, req.label, req.accepted)
    return {"label": req.label, "accepted": req.accepted, "all_accepted": sorted(accepted)}


@app.post("/api/narration/generate")
def generate_narration_endpoint(req: NarrationGenerateRequest):
    """Generate (or resume) one chapter's narration as a background job.
    400s immediately if the chapter isn't scene-chunked yet (or is on the
    older pre-emotion schema) -- surfaced clearly rather than a job failing
    with an opaque error.
    """
    name = config.book_name()
    text = _book_text_path(name).read_text(encoding="utf-8")
    detected = _read_chapters(name)
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    vault = config.vault_path()

    status = narration.chapter_status(vault, name, req.label, characters)
    if status["status"] == "tts_unreachable":
        raise HTTPException(400, f"The TTS server is unreachable -- start it before generating. ({status.get('error', '')})")
    if status["status"] in ("not_chunked", "needs_rechunk"):
        raise HTTPException(400, f"Chapter {req.label} {status['status'].replace('_', ' ')} -- run scene chunking for it first.")

    def run(progress_callback, cancel_event):
        return narration.generate_chapter_narration(
            vault, name, req.label, characters, progress_callback=progress_callback, cancel_event=cancel_event,
        )

    job_id = _start_job(run, name, kind="narration")
    return {"job_id": job_id}


@app.post("/api/narration/generate-all")
def generate_all_narration_endpoint():
    """Generate every chapter's narration that isn't already done, in one
    background job -- long-running (book-length), uses the page-level job
    progress UI on the frontend rather than a lightweight per-card one.
    """
    name = config.book_name()
    text = _book_text_path(name).read_text(encoding="utf-8")
    detected = _read_chapters(name)
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    vault = config.vault_path()

    def run(progress_callback, cancel_event):
        return narration.generate_all_chapters_narration(
            text, detected, characters, vault, name, progress_callback=progress_callback, cancel_event=cancel_event,
        )

    job_id = _start_job(run, name, kind="narration_batch")
    return {"job_id": job_id}


class GenerateChaptersRequest(BaseModel):
    labels: list[str]


@app.post("/api/narration/generate-chapters")
def generate_chapters_endpoint(req: GenerateChaptersRequest):
    """Render a named set of chapters in one job -- what the QC pass's
    "regenerate flagged" action runs.

    Distinct from generate-all in one way that matters: a chapter reporting
    "done" is still rendered when it is named here. "done" comes from the
    manifest fast path, which cannot see that a chapter's units no longer
    match its clips, so a stale chapter is invisible to a whole-book run.
    Chapters marked finished are skipped even when named.
    """
    if not req.labels:
        raise HTTPException(400, "No chapters selected.")
    name = config.book_name()
    text = _book_text_path(name).read_text(encoding="utf-8")
    detected = _read_chapters(name)
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    vault = config.vault_path()

    def run(progress_callback, cancel_event):
        return narration.generate_all_chapters_narration(
            text, detected, characters, vault, name, only_labels=req.labels,
            progress_callback=progress_callback, cancel_event=cancel_event,
        )

    job_id = _start_job(run, name, kind="narration_batch")
    return {"job_id": job_id}


class RepairEndingsRequest(BaseModel):
    labels: list[str] | None = None     # None = every chapter
    skip_finished: bool = True


@app.post("/api/narration/repair-endings")
def repair_clip_endings(req: RepairEndingsRequest = RepairEndingsRequest()):
    """Render again, on other seeds, every clip that ends in a burst of noise
    after its line (lib/clip_ending.py), then rebuild those chapters. Breeze
    only. New renders do this as they go (breeze_narration.retry_ending);
    this is for chapters rendered before."""
    if audio_backend.active() != "breeze":
        raise HTTPException(400, "Clip-ending repair is for Breeze projects.")
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    vault = config.vault_path()
    labels = req.labels or _all_unit_labels(name)
    import breeze_narration

    def run(progress_callback, cancel_event):
        result = breeze_narration.repair_clip_endings(vault, name, characters, labels, skip_finished=req.skip_finished,
                                                      progress_callback=progress_callback, cancel_event=cancel_event)
        qc.apply_repair(vault, name, result)       # the saved QC report says what is left
        return result

    return {"job_id": _start_job(run, name, kind="repair_endings"), "chapters": len(labels)}


def _live_unit_labels(name: str) -> set:
    """Every unit label the book has now, those hidden by skipped chapters
    included (their audio is still theirs). Empty without a text or chapters."""
    path = _book_text_path(name)
    chapters = _read_chapters(name)
    if not path.is_file() or not chapters:
        return set()
    return {u["label"] for u in series_migration._every_unit(path.read_text(encoding="utf-8"), chapters)}


@app.get("/api/audio/leftovers")
def audio_leftovers(name: str = None):
    """Rendered audio under chapter labels the book no longer has (#53), per
    backend, largest first -- a report; removing is the POST below."""
    name = _asked_book(name)
    items = stranded_audio.find(config.vault_path(), name, _live_unit_labels(name))
    return {"items": items, "bytes": sum(i["bytes"] for i in items)}


class LeftoverKey(BaseModel):
    backend: str
    label: str


class LeftoversRemove(BaseModel):
    items: list[LeftoverKey]


@app.post("/api/audio/leftovers/remove")
def remove_audio_leftovers(req: LeftoversRemove):
    """Delete the listed leftovers, judged again now (stranded_audio.remove).
    Holds the book: a render writes into these trees."""
    name = config.book_name()
    with _hold_book(name, "A job is running for this book -- wait for it to finish first."):
        result = stranded_audio.remove(config.vault_path(), name, _live_unit_labels(name),
                                       {(i.backend, i.label) for i in req.items})
    logging.getLogger("uvicorn.error").info(
        f"{name}: removed leftover audio under {result['removed']} old label(s), {result['bytes'] / 1e9:.2f} GB.")
    return result


@app.post("/api/narration/qc-pass")
def narration_qc_pass():
    """Run every quality check over every chapter in one background job.

    Exists because the per-chapter "Check doubled" button is one click and
    one reading of the result per chapter -- 61 of each for this book. The
    pass also skips audio inspection on chapters that still need rendering,
    which the per-chapter button cannot know to do.

    A finished pass is saved with the book (qc.save_report, #43) and read
    back by GET /api/narration/qc-report. Not open to read-only visitors any
    more (#37): it took the book's job lock and decoded every clip, so a link
    could keep the book busy by clicking again; they read the saved report.
    """
    name = config.book_name()
    text = _book_text_path(name).read_text(encoding="utf-8")
    detected = _read_chapters(name)
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    vault = config.vault_path()

    def run(progress_callback, cancel_event):
        result = qc.run_pass(vault, name, text, detected, characters,
                             progress_callback=progress_callback, cancel_event=cancel_event)
        if not cancel_event.is_set():
            qc.save_report(vault, name, result)
        return result

    job_id = _start_job(run, name, kind="qc_pass")
    return {"job_id": job_id}


@app.get("/api/narration/qc-report")
def narration_qc_report(name: str = None):
    """The last finished QC pass of this book's active backend, or null."""
    name = _asked_book(name)
    return {"report": qc.load_report(config.vault_path(), name)}


@app.get("/api/narration/qc-checks")
def narration_qc_checks():
    """What the QC pass runs. Lets the UI describe the pass without keeping
    its own copy of the list."""
    return {"checks": qc.describe()}


def _is_stand_in(c: dict, characters_dir: Path) -> bool:
    """An entry auto-assign made for a script label (resolve_orphan_speakers):
    a generic voice, no profile, no page of Phase B's."""
    return (c.get("voice_mode") == "archetype" and not c.get("voice_description")
            and not (characters_dir / f"{character_modeling._safe_filename(c.get('name', ''))}.md").is_file())


@app.get("/api/characters/unresolved-speakers")
def unresolved_speakers():
    """Every script speaker that resolves to nobody, with real sample lines
    so a human can tell WHO it is before anything is auto-assigned.

    Auto-assignment infers demographics from dialogue and hands out a
    generic archetype, which is right for a genuine walk-on and wrong for
    the cases worth a human glance: a mislabelled placeholder covering a
    two-way conversation, or something like a LitRPG interface that should
    arguably be one deliberate voice rather than a random villager.

    `suggestions` are existing cast members whose name/aliases look close,
    so re-attaching a speaker to a character already in the book (the most
    common real fix) is one click rather than a search.
    """
    name = config.book_name()
    vault = config.vault_path()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    # Only the units that currently exist. Unit labels are recomputed from the
    # chapter list on every request, so a change to the labelling scheme
    # strands every script written under the old one -- and a bare glob counts
    # the stranded copy alongside its replacement, doubling every tally here.
    live = set(_chunked_labels(name))
    samples = speaker_matching.collect_unmatched_speaker_samples(vault, name, characters,
                                                                labels=live)

    known = [c["name"] for c in characters if c.get("name")]
    contested = speaker_matching.build_alias_index(characters).ambiguous
    rows = []
    for raw, info in samples.items():
        # Characters already called this come first: with two of them the name
        # matches neither, and picking one is the whole fix.
        called = contested.get(speaker_matching._normalize(raw), [])
        close = called + [n for n in difflib.get_close_matches(raw.title(), known, n=3, cutoff=0.6)
                          if n not in called]
        rows.append({
            "speaker": raw,
            "line_count": info.get("line_count", 0),
            "chapters": info.get("chapters", [])[:6],
            "samples": info.get("lines", [])[:4],
            "suggestions": close,
            "contested": called,
        })
    rows.sort(key=lambda r: -r["line_count"])

    # Auto-assigned fallback stubs are listed too, with their own sample
    # lines. They are the OTHER half of "characters without identity": once
    # auto-assign has run, nothing is unmatched any more, but a placeholder
    # label covering a two-way conversation, or a LitRPG interface that got
    # handed a random villager voice, is exactly what a human should still
    # get a look at. Identified as archetype entries Phase B never owned
    # (no consolidated page) -- precisely what resolve_orphan_speakers adds.
    characters_dir = vault_lib.book_dir(vault, name) / "Characters"
    by_name = {c.get("name"): c for c in characters}
    auto = []
    for c in characters:
        if not _is_stand_in(c, characters_dir):
            continue
        labels = {c.get("name", "").upper(), *(a.upper() for a in (c.get("aliases") or []))}
        auto.append({
            "name": c.get("name"),
            "aliases": c.get("aliases") or [],
            "archetype": c.get("archetype"),
            "sex": c.get("sex"), "age_bucket": c.get("age_bucket"),
            "labels": sorted(labels),
        })

    # Attach real sample lines to each stub, from the script itself.
    if auto:
        wanted = {lbl: a for a in auto for lbl in a["labels"]}
        found = {}
        for script_path in sorted((vault_lib.book_dir(vault, name) / "script").glob("Chapter *.json")):
            if script_path.stem.removeprefix("Chapter ").strip() not in live:
                continue  # stranded script from an earlier labelling scheme
            try:
                lines = json.loads(script_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            for line in lines:
                raw = (line.get("speaker") or "").upper()
                if raw in wanted and len(found.setdefault(raw, [])) < 4:
                    found[raw].append(line.get("text", "")[:160])
        for a in auto:
            a["samples"] = [t for lbl in a["labels"] for t in found.get(lbl, [])][:4]
            a["line_count"] = sum(len(found.get(lbl, [])) for lbl in a["labels"])
        auto.sort(key=lambda a: -len(a["samples"]))

    return {"unresolved": rows, "auto_assigned": auto,
            "archetypes": sorted(generic_cast.ARCHETYPES), "characters": sorted(known)}


class ApplyResolutionsRequest(BaseModel):
    # [[unit label, line index, character name], ...] -- keyed by LINE, not by
    # script label, because one label can cover two speakers in a conversation
    # and rewriting every line carrying it would misattribute half of them.
    # Only the entries a human kept from the dry run's proposal. An optional
    # 4th value is the script label the line had when it was reviewed: a line
    # that no longer carries it (chunked again meanwhile) is left alone.
    resolutions: list


class AssignSpeakerRequest(BaseModel):
    speaker: str                 # the raw script label, e.g. "MAN IN COVERALLS"
    target: str                  # existing character name, an archetype name, or "__narrator__"
    mode: str = "alias"          # "alias" | "archetype" | "narrator"


@app.post("/api/characters/assign-speaker")
def assign_speaker(req: AssignSpeakerRequest):
    """Resolve ONE unmatched speaker by hand.

    "alias"     -- attach the label to an existing character, so every line
                   it speaks becomes that character's (the usual fix for a
                   spelling variant or a title the extractor missed).
    "narrator"  -- same, onto the Narrator.
    "archetype" -- create a supporting-cast entry for it with a chosen
                   generic voice, i.e. what auto-assign would do, but with
                   the archetype picked deliberately rather than inferred.

    Script files are never rewritten: attaching an alias is reversible and
    keeps the extractor's raw output intact, whereas editing the scripts
    would invalidate their hashes and force a re-chunk.
    """
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet.")
    with _hold_book(name, "A job is running for this book -- wait for it to finish first."):
        characters = json.loads(path.read_text(encoding="utf-8"))

        # The label's own stand-in, when auto-assign made one. Its NAME would
        # beat any alias, so it goes when the label is given to someone else and
        # is re-cast in place when only its archetype changes: both used to
        # answer "done" and change nothing.
        characters_dir = vault_lib.book_dir(config.vault_path(), name) / "Characters"
        key = speaker_matching._normalize(req.speaker)

        def stand_in(cast):
            return next((i for i, c in enumerate(cast) if speaker_matching._normalize(c.get("name") or "") == key
                         and _is_stand_in(c, characters_dir)), None)

        if req.mode in ("alias", "narrator"):
            target = character_modeling.NARRATOR_NAME if req.mode == "narrator" else req.target
            with fileio.path_lock(path):
                characters = json.loads(path.read_text(encoding="utf-8"))
                keeper = next((c for c in characters if c.get("name") == target), None)
                if keeper is None:
                    raise HTTPException(404, f"No character named {target!r}.")
                old = stand_in(characters)
                if old is not None and characters[old] is not keeper:
                    _backup_characters(path)
                    del characters[old]
                speaker_matching.claim(characters, keeper, [req.speaker])
                fileio.atomic_write_text(path, json.dumps(characters, indent=2, ensure_ascii=False))
            return {"speaker": req.speaker, "assigned_to": target, "mode": req.mode}

        if req.mode == "archetype":
            if req.target not in generic_cast.ARCHETYPES:
                raise HTTPException(400, f"Unknown archetype {req.target!r}.")
            old = stand_in(characters)
            if old is not None:
                characters_store.patch_character(path, old, characters[old]["name"], {"archetype": req.target})
                return {"speaker": req.speaker, "assigned_to": req.target, "mode": "archetype", "added": 0}
            added = characters_store.add_characters(path, [{
                "name": req.speaker.title(),
                "aliases": [req.speaker],
                speaker_matching.CLAIMED: [req.speaker],
                "voice_mode": "archetype",
                "archetype": req.target,
                "chapters_present": [],
            }])
            return {"speaker": req.speaker, "assigned_to": req.target, "mode": "archetype", "added": added}

        raise HTTPException(400, f"Unknown mode {req.mode!r}.")


@app.post("/api/narration/resolve-orphan-speakers")
def resolve_orphan_speakers_endpoint():
    """Give every unmatched script speaker (the per-chapter card's
    "Unmatched speakers" list) a real stub characters.json entry routed to
    the nearest-matching generic archetype voice by inferred sex/age, so
    their lines actually get narrated instead of being silently dropped by
    resolve_chapter_units. Background job -- one LLM call per unmatched
    speaker. Idempotent: a speaker already given a stub entry exact-matches
    by name on a re-run and won't show up as unmatched again.
    """
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    vault = config.vault_path()

    # Resolved here, not inside the job: _chunked_labels raises HTTPException
    # when no chapters have been detected, which is a 400 the caller should see
    # rather than a job that starts and then fails in the console.
    live = set(_chunked_labels(name))

    def run(progress_callback, cancel_event):
        return character_modeling.resolve_orphan_speakers(vault, name, progress_callback=progress_callback,
                                                          cancel_event=cancel_event, labels=live)

    job_id = _start_job(run, name, kind="orphan_speakers")
    return {"job_id": job_id}


@app.get("/api/narration/audio")
def narration_audio(label: str):
    """Serve a finished chapter's narration wav. Path-traversal guarded --
    `label` is a user-controlled query param, same posture as every other
    audio-serving endpoint in this file.
    """
    name = config.book_name()
    vault = config.vault_path()
    path = narration.resolve_chapter_audio_path(vault, name, label)
    if path is None:
        raise HTTPException(404, "No finished narration for that chapter.")
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "no-store"})  # see voice_samples_audio's comment on why


class MergeRequest(BaseModel):
    indices: list[int]  # positions in characters.json -- see note below on why not name
    merged: dict  # the final character, built client-side by the merge-diff modal (see app.js)
    # Who the page showed at those positions. A position names whoever is there
    # NOW: after another merge (or in a second tab) that is someone else.
    names: list[str] | None = None


# Undo covers a session; these are what is left of an older mistake.
CAST_BACKUPS_KEPT = 10


def _backup_characters(path: Path) -> None:
    """Keep the previous cast beside it before a destructive edit.

    Called under path_lock, like the migration's shared-file snapshots;
    timestamps keep successive edits from replacing the previous backup.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    shutil.copyfile(path, path.with_name(f"{path.name}.{stamp}.backup"))
    for old in sorted(path.parent.glob(f"{path.name}.*.backup"))[:-CAST_BACKUPS_KEPT]:
        old.unlink(missing_ok=True)


@app.post("/api/characters/merge")
def merge_characters(req: MergeRequest):
    """Replace the characters at `req.indices` with the single character
    `req.merged` -- built entirely client-side by a per-field diff/merge
    modal (Perforce-style: each field defaults to blank, the user picks
    which source character's value to keep per field, aliases/
    chapters_present auto-union). No server-side merge heuristic anymore --
    this used to auto-pick "first non-unknown value wins" server-side, but
    that made it impossible to deliberately discard a bad field (e.g.
    consolidating a pile of thin/junk characters down to one placeholder
    without also keeping whichever one happened to have *a* non-"unknown"
    voice_description).

    Identified by list position, not `name` -- found live that name isn't
    unique (a cast with several literal "Unknown" entries, exactly the
    kind of junk merge exists to clean up) collapses distinct characters
    together the moment two share a name, both in a `{name: char}` dict
    server-side and in a name-keyed Set client-side.
    """
    if len(req.indices) < 2:
        raise HTTPException(400, "Need at least two characters to merge.")
    if not req.merged.get("name"):
        raise HTTPException(400, "The merged character needs a name.")
    book = config.book_name()
    path = _characters_path(book)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    _refuse_while_cast_rewritten(book)
    outcome = {}
    listed = json.loads(path.read_text(encoding="utf-8"))
    others = [listed[i].get("name") for i in req.indices
              if 0 <= i < len(listed) and listed[i].get("name") != req.merged["name"]]
    undo.name_step(f"Merge {', '.join(map(str, others[:3]))}{' ...' if len(others) > 3 else ''} "
                   f"into {req.merged['name']}" if others else "Merge characters")

    def apply():
        # Locked read-modify-write -- the other half of the stale-write race a
        # concurrent voice-gen job's characters_store.patch_character guards
        # against from its side; this closes it from the merge/PATCH side too.
        with fileio.path_lock(path):
            all_characters = json.loads(path.read_text(encoding="utf-8"))
            bad = [i for i in req.indices if not (0 <= i < len(all_characters))]
            if bad:
                raise HTTPException(404, f"Character index/indices out of range: {bad}")
            if req.names is not None and req.names != [all_characters[i].get("name") or "" for i in req.indices]:
                raise HTTPException(409, "The cast changed since this list was loaded, so nothing was merged. "
                                         "Reload the page and pick the characters again.")

            indices = set(req.indices)
            merged = dict(req.merged)
            # Every merged-away name becomes an alias, in both merge modes: a
            # field-by-field merge used to keep only the members' aliases, so a
            # script's "RONALD" lines lost their speaker when "Ronald" was merged
            # into a newly named character.
            absorbed = [all_characters[i].get("name") for i in sorted(indices)
                        if all_characters[i].get("name") and all_characters[i].get("name") != merged["name"]]
            # They are the user's choice, as are the names the members were given
            # before: another character's alias of the same text does not contest
            # them (speaker_matching.claims).
            kept_aliases = {speaker_matching._normalize(a) for a in merged.get("aliases") or []}
            given = [a for i in sorted(indices) for a in all_characters[i].get(speaker_matching.CLAIMED) or []
                     if speaker_matching._normalize(a) in kept_aliases]
            speaker_matching.claim([merged] + [c for i, c in enumerate(all_characters) if i not in indices],
                                   merged, absorbed + given)
            # A kept character with no voice takes an absorbed one's (seed, Breeze
            # design) and its clips. Seen live: the voiced "Yula" merged away
            # under an unvoiced duplicate lost her seed and her clips.
            members = [all_characters[i] for i in sorted(indices)]
            adopted_from = character_modeling.adopt_voice(merged, members, book)
            if adopted_from and _has_clips(book, adopted_from):
                merged[PENDING_VOICE] = {"from": adopted_from, "status": "pending"}
            result = [merged] + [c for i, c in enumerate(all_characters) if i not in indices]
            _backup_characters(path)
            fileio.atomic_write_text(path, json.dumps(result, indent=2, ensure_ascii=False))
        # ...and where Phase B looks: their clusters join the kept one and their
        # pages are set aside, so the next extraction cannot bring them back.
        folded = character_modeling.fold_into(config.vault_path(), book, merged["name"], absorbed)
        cast_proposals.resolve_merged(config.vault_path(), book, [merged["name"], *absorbed])
        outcome.update(characters=result, folded=folded, adopted_voice_from=adopted_from,
                       transfer=merged.get(PENDING_VOICE) and (adopted_from, merged["name"]))

    # Copying clips is a job, and a job may be refused (another one is running
    # for this book). The book is reserved FIRST and the merge applied under
    # that reservation, so a refusal leaves everything as it was (PR #82
    # review: the cast was merged and the clips never followed).
    if _merge_copies_clips(book, path, req):
        job_id = _start_job(_voice_transfer_job(book, outcome), book, kind="voice_import", prepare=apply)
    else:
        apply()
        job_id = None
        if outcome.get("transfer"):
            # Clips appeared between the look and the lock: the character says
            # so (PENDING_VOICE) and the transfer can be retried.
            outcome["transfer_pending"] = True
    return {**{k: v for k, v in outcome.items() if k != "transfer"}, "job_id": job_id}


# Jobs that write characters.json from the copy they read when they started
# (Phase B writes its whole cast after every character it consolidates) or
# relabel it: a cast edit made meanwhile is silently undone by their next
# write -- a merge's absorbed characters came back (review 2026-10-13). Edits
# are refused while one runs; any other job leaves the cast to these routes.
CAST_REWRITING_JOBS = {"extract": "Character extraction", "migrate": "The migration",
                       "crawl_apply": "Adding chapters", "crawl_chapter": "Refreshing a chapter"}


def _refuse_while_cast_rewritten(book: str) -> None:
    busy = [j for j in jobs.active_for_book(book) if j.kind in CAST_REWRITING_JOBS]
    if busy:
        raise HTTPException(409, f"{CAST_REWRITING_JOBS[busy[0].kind]} is running for {book!r} and rewrites the cast "
                                 f"when it saves, which would undo this change. Wait for it to finish (or cancel it), "
                                 f"then try again.")


# A voice transfer that has not finished, on the character receiving it:
# {"from": <source name>, "status": "pending" | "failed", "error"?}. Cleared
# when the clips are in place; an idle pending or failed one is retried from the Cast tab
# (POST /api/characters/voice-transfer/retry). The seed and design are
# already on the character -- only the clips are missing.
PENDING_VOICE = "voice_transfer"


def _voice_transfer_retry_state(book: str, characters: list) -> None:
    """Annotate the response, leaving the persisted unfinished marker intact.

    Jobs do not survive server exit. A pending marker alone cannot prove
    copying is still running. Any live job for the book blocks retry; the
    retry route reserves the book again rather than trusting this snapshot.
    """
    idle = not jobs.active_for_book(book)
    for character in characters:
        marker = character.get(PENDING_VOICE)
        if marker:
            character[PENDING_VOICE] = {**marker, "retryable": idle}


def _has_clips(book: str, name: str) -> bool:
    folder = voice_paths.folder(book, voice_paths.MAIN_CHARACTERS, name)
    return folder.is_dir() and any(folder.glob("*.wav"))


def _merge_copies_clips(book: str, path: Path, req) -> bool:
    """Whether this merge will copy clips -- a look at the cast as it is now.
    apply() decides again under the lock; the two only differ in a race."""
    try:
        cast = json.loads(path.read_text(encoding="utf-8"))
        members = [cast[i] for i in sorted(set(req.indices)) if 0 <= i < len(cast)]
    except (OSError, ValueError):
        return False
    donor = character_modeling.adopt_voice(dict(req.merged), members, book)
    return bool(donor) and _has_clips(book, donor)


def _set_voice_transfer(book: str, name: str, marker) -> None:
    path = _characters_path(book)
    with fileio.path_lock(path):
        cast = json.loads(path.read_text(encoding="utf-8"))
        target = next((c for c in cast if c.get("name") == name), None)
        if target is None:
            return
        if marker is None:
            target.pop(PENDING_VOICE, None)
        else:
            target[PENDING_VOICE] = marker
        fileio.atomic_write_text(path, json.dumps(cast, indent=2, ensure_ascii=False))


def _voice_transfer_job(book: str, outcome: dict):
    """The job body for a reserved merge / fold / retry: copy (and, for Qwen,
    re-register) the source's clips as the kept character's voice. Under the
    new name the clips are new registry names, so its lines re-render. A
    failure is written on the character, so it can be retried."""
    def run(progress_callback, cancel_event):
        transfer = outcome.get("transfer")
        if not transfer:
            return {"copied": False}
        source, kept = transfer
        try:
            cast = json.loads(_characters_path(book).read_text(encoding="utf-8"))
            character = next((c for c in cast if c.get("name") == kept), None)
            result = voice_packs.import_pack(
                voice_paths.root(), book, voice_paths.MAIN_CHARACTERS, source,
                book, voice_paths.MAIN_CHARACTERS, kept,
                character=character, progress_callback=progress_callback,
            )
        except Exception as e:
            _set_voice_transfer(book, kept, {"from": source, "status": "failed", "error": f"{type(e).__name__}: {e}"})
            raise
        _set_voice_transfer(book, kept, None)
        return result
    return run


class VoiceTransferRetry(BaseModel):
    name: str   # the character waiting for its clips


@app.post("/api/characters/voice-transfer/retry")
def retry_voice_transfer(req: VoiceTransferRetry):
    book = config.book_name()
    path = _characters_path(book)
    outcome = {}

    def prepare():
        # Re-read only after reservation, under the cast lock: another retry
        # may have finished and cleared the marker since the UI loaded it.
        with fileio.path_lock(path):
            cast = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
            target = next((c for c in cast if c.get("name") == req.name), None)
            marker = (target or {}).get(PENDING_VOICE)
            if not marker:
                raise HTTPException(404, f"{req.name!r} has no voice transfer to retry.")
            if not _has_clips(book, marker["from"]):
                raise HTTPException(409, f"{marker['from']!r} has no clips left to copy -- generate {req.name}'s voice instead.")
            outcome["transfer"] = (marker["from"], req.name)
            target[PENDING_VOICE] = {"from": marker["from"], "status": "pending"}
            fileio.atomic_write_text(path, json.dumps(cast, indent=2, ensure_ascii=False))

    job_id = _start_job(_voice_transfer_job(book, outcome), book, kind="voice_import",
                        prepare=prepare)
    return {"job_id": job_id}


class FoldPage(BaseModel):
    page: str
    into: str


@app.post("/api/characters/fold-page")
def fold_page(req: FoldPage):
    """Repair for a merge done before merges folded Phase B: a Characters/
    page no cast entry owns (character_modeling.orphan_pages) is folded into
    the character it was merged into -- its name becomes an alias, its cluster
    joins that character's, its page is set aside. The page's character may
    have left clips under its name (one a re-clustering dropped); a target
    with no voice adopts them, reserved first as a merge is."""
    vault_path, name = config.vault_path(), config.book_name()
    if req.page not in character_modeling.orphan_pages(vault_path, name):
        raise HTTPException(400, f"{req.page!r} is not a leftover page.")
    undo.name_step(f"Merge the leftover page {req.page}")
    _refuse_while_cast_rewritten(name)
    path = _characters_path(name)
    outcome = {}

    def apply():
        with fileio.path_lock(path):
            cast = json.loads(path.read_text(encoding="utf-8"))
            target = next((c for c in cast if c.get("name") == req.into), None)
            if target is None:
                raise HTTPException(404, f"No character named {req.into!r}.")
            speaker_matching.claim(cast, target, [req.page])
            copies = not character_modeling.has_voice(target, name) and _has_clips(name, req.page)
            if copies:
                target[PENDING_VOICE] = {"from": req.page, "status": "pending"}
            _backup_characters(path)
            fileio.atomic_write_text(path, json.dumps(cast, indent=2, ensure_ascii=False))
        outcome.update(character_modeling.fold_into(vault_path, name, req.into, [req.page]))
        cast_proposals.resolve_merged(vault_path, name, [req.into, req.page])
        outcome.update(adopted_voice_from=req.page if copies else None,
                       transfer=copies and (req.page, req.into))

    cast = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    target = next((c for c in cast if c.get("name") == req.into), None)
    if target is not None and not character_modeling.has_voice(target, name) and _has_clips(name, req.page):
        job_id = _start_job(_voice_transfer_job(name, outcome), name, kind="voice_import", prepare=apply)
    else:
        apply()
        job_id = None
    return {**{k: v for k, v in outcome.items() if k != "transfer"}, "job_id": job_id}


@app.get("/api/characters/proposals")
def list_cast_proposals():
    """What the last extraction would have changed about established
    characters, had they not been frozen (lib/cast_proposals.py)."""
    return {"proposals": cast_proposals.open_ones(config.vault_path(), config.book_name())}


@app.post("/api/characters/proposals/{proposal_id}/dismiss")
def dismiss_cast_proposal(proposal_id: str):
    hit = cast_proposals.set_status(config.vault_path(), config.book_name(), proposal_id, "dismissed")
    if hit is None:
        raise HTTPException(404, "No such proposal.")
    return hit


@app.post("/api/characters/proposals/{proposal_id}/apply")
def apply_cast_proposal(proposal_id: str):
    """Apply an identity proposal: set the proposed sex or age. That is what
    re-casts a voice (breeze_casting.needs_cast), which is why it is asked.
    Duplicates and links are applied by merging the two (the Merge dialog),
    which closes them."""
    vault_path, name = config.vault_path(), config.book_name()
    proposal = next((p for p in cast_proposals.open_ones(vault_path, name) if p.get("id") == proposal_id), None)
    if proposal is None:
        raise HTTPException(404, "No such open proposal.")
    if proposal.get("kind") not in ("identity", "narrator"):
        raise HTTPException(400, "Merge the two characters to apply this one.")
    with _hold_book(name, f"A job is running for {name!r} -- wait for it to finish first."):
        path = _characters_path(name)
        with fileio.path_lock(path):
            cast = json.loads(path.read_text(encoding="utf-8"))
            target = next((c for c in cast if c.get("name") == proposal["name"]), None)
            if target is None:
                raise HTTPException(404, f"No character named {proposal['name']!r} any more.")
            if proposal["kind"] == "narrator":
                # The narration voice read from the book: its old design goes, so
                # Enrich casts it again; the voice is regenerated on Step 3.
                target.update(proposal["proposed"])
                narrator_analysis.reset_voice_fields(target)
            else:
                target[proposal["field"]] = proposal["proposed"]
            _backup_characters(path)
            fileio.atomic_write_text(path, json.dumps(cast, indent=2, ensure_ascii=False))
        return {"proposal": cast_proposals.set_status(vault_path, name, proposal_id, "applied"), "character": target}


@app.patch("/api/characters/{index}")
def update_character(index: int, updates: dict):
    """Direct field edit from the character card's expanded view (item 8)
    -- any subset of characters.json's fields, applied in place. No
    validation against the voice-enrichment schema here deliberately: this
    is a free-text editor for the extracted/consolidated profile fields,
    not the enrichment fields (which come from a real LLM pass with its own
    fixed vocabularies, see voice_enrichment.py).

    Identified by list position -- see merge_characters' docstring for why
    `name` isn't a safe identifier here (this endpoint used to silently
    always edit whichever same-named character came first in the file).
    """
    path = _characters_path(config.book_name())
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet.")
    _refuse_while_cast_rewritten(config.book_name())
    with fileio.path_lock(path):
        all_characters = json.loads(path.read_text(encoding="utf-8"))
        if not (0 <= index < len(all_characters)):
            raise HTTPException(404, f"No character at index {index}.")
        undo.name_step(f"Edit {all_characters[index].get('name') or 'a character'}")
        all_characters[index].update(updates)
        fileio.atomic_write_text(path, json.dumps(all_characters, indent=2, ensure_ascii=False))
    return all_characters[index]


@app.post("/api/characters/reset")
def reset_characters(scripts: bool = False):
    """Wipes every artifact the character-extraction run produced for the
    current book -- Chapter */ notes, Characters/ pages, the clustering
    checkpoint, the running index, and characters.json (which also holds
    the enrichment fields). See character_modeling.reset_book's docstring
    for why this is a genuinely separate action from "Start Fresh"
    (skip_existing=False / force=True): those redo *processing*, they
    don't delete stale files a previous buggy run left on disk. A book's
    text/chapters are untouched; scene-chunking output too, unless `scripts`
    -- the dialog offers it, because scripts outliving their cast name
    speakers that no longer exist.
    """
    name = config.book_name()
    vault = config.vault_path()
    with _hold_book(name, f"A job is already running for {name!r} -- cancel or wait for it, then reset."):
        character_modeling.reset_book(vault, name)
        if scripts:
            scene_chunking.reset_chunking(vault, name)
        return {"reset": True, "scripts": scripts}


@app.post("/api/characters/enrich")
def enrich_characters(reasoning_effort: str = "low", model: str | None = None, extend_only: bool = False):
    """Resolve both backends' voice fields for every character missing them.
    `extend_only`: just the Breeze half for characters enriched before Breeze
    existed (the "Extend to Breeze" action) -- their Qwen fields are kept."""
    vault = config.vault_path()
    name = config.book_name()
    projects.record_stage(projects.active_project(), "enrich",
                          model=model, reasoning_effort=reasoning_effort)

    # Sized from the chosen preset's slot count, same as Phase A and the
    # rewrite pass. Enrichment is many small independent calls -- one per
    # character -- so it is one of the stages parallelism helps most, and it
    # was previously pinned to DEFAULT_MODEL's slot count with no way to say
    # otherwise. See issue #15.
    workers = None
    if model:
        match = next((p for p in llm.list_presets() if p["id"] == model), None)
        if match is None:
            raise HTTPException(400, f"Unknown model preset {model!r}.")
        workers = match["parallel"]

    def run(progress_callback, cancel_event):
        if model:
            progress_callback({"message": f"Enrichment on preset {model!r} ({workers} worker(s)), "
                                          f"thinking={reasoning_effort!r}."})
        return voice_enrichment.enrich_cast(
            vault, name, progress_callback=progress_callback, cancel_event=cancel_event,
            reasoning_effort=reasoning_effort, model=model, workers=workers, extend_only=extend_only,
        )

    job_id = _start_job(run, name, kind="enrich")
    return {"job_id": job_id}


def _live_labels(name: str) -> list:
    text = _book_text_path(name).read_text(encoding="utf-8")
    return [u["label"] for u in character_modeling.merge_short_chapters(_read_chapters(name), text=text)]


@app.get("/api/breeze/readiness")
def breeze_readiness():
    """What the Breeze backend still lacks in text data this book already has:
    characters with no Breeze voice design, script lines with no direction.
    Both are filled by "Extend to Breeze" (cast: enrich?extend_only=true,
    scripts: /api/breeze/extend-scripts) without touching any Qwen field."""
    name = config.book_name()
    path = _characters_path(name)
    characters = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    to_cast = [c for c in characters if breeze_casting.needs_cast(c)]
    try:
        labels = _live_labels(name)
    except (HTTPException, OSError):
        labels = []
    return {
        "cast": {"total": len(characters), "enriched": len(characters) - len(to_cast),
                 "missing_design": len(to_cast)},
        "scripts": breeze_extend.status(config.vault_path(), name, labels),
        "vocal_events": vocal_events.status(config.vault_path(), name, labels),
    }


@app.post("/api/breeze/extend-scripts")
def extend_scripts(reasoning_effort: str = "low", model: str | None = None):
    """Extend to Breeze, scripts: write a `direction` onto every line chunked
    before directions existed. Text, speakers and tags are never changed."""
    name = config.book_name()
    vault = config.vault_path()
    labels = _live_labels(name)
    workers = None
    if model:
        match = next((p for p in llm.list_presets() if p["id"] == model), None)
        if match is None:
            raise HTTPException(400, f"Unknown model preset {model!r}.")
        workers = match["parallel"]

    def run(progress_callback, cancel_event):
        return breeze_extend.extend_scripts(
            vault, name, labels, progress_callback=progress_callback, cancel_event=cancel_event,
            reasoning_effort=reasoning_effort, model=model, workers=workers,
        )

    return {"job_id": _start_job(run, name, kind="extend_directions")}


@app.get("/api/breeze/vocal-events/diff")
def vocal_events_diff(label: str):
    """One chapter's lines as Breeze reads them against the chunked script --
    the Vocal events tab's review view (vocal_events.chapter_diff)."""
    name = config.book_name()
    if label not in _live_labels(name):
        raise HTTPException(404, f"No chapter {label!r} in this book.")
    try:
        return vocal_events.chapter_diff(config.vault_path(), name, label)
    except narration.ChapterNotReadyError as e:
        raise HTTPException(409, str(e))


@app.post("/api/breeze/vocal-events")
def add_vocal_events(reasoning_effort: str = "low", model: str | None = None, force: bool = False):
    """Put Breeze vocal events ("(laugh) Yes!") into the Breeze layer of every
    chapter that needs them -- new chapters whole, reworded ones around their
    changed lines only -- or every chapter from scratch, `force`.
    Narration-driven ones always; implied ones at the book's density, capped
    in code. See lib/vocal_events.py. Qwen never reads this layer."""
    name = config.book_name()
    vault = config.vault_path()
    labels = _live_labels(name)
    workers = None
    if model:
        match = next((p for p in llm.list_presets() if p["id"] == model), None)
        if match is None:
            raise HTTPException(400, f"Unknown model preset {model!r}.")
        workers = match["parallel"]

    def run(progress_callback, cancel_event):
        return vocal_events.run(vault, name, labels, progress_callback=progress_callback,
                                cancel_event=cancel_event, reasoning_effort=reasoning_effort,
                                model=model, workers=workers, force=force)

    return {"job_id": _start_job(run, name, kind="vocal_events")}


@app.post("/api/breeze/vocal-events/remove")
def remove_vocal_events():
    """Remove every vocal event of the book (vocal_events.remove_all). No model
    call; rendered chapters re-render only the lines that had one."""
    if projects.active_project() is None:
        raise HTTPException(409, "Load a project first.")
    name = config.book_name()
    with _hold_book(name, "A job is running for this book -- wait for it to finish first."):
        return vocal_events.remove_all(config.vault_path(), name)


class VocalDensityRequest(BaseModel):
    density: str


@app.post("/api/breeze/vocal-events/density")
def set_vocal_density(req: VocalDensityRequest):
    """The book's vocal-events density. Applied at once where the stored
    proposals allow it (no model call); chapters that need more than the
    model was asked for are left for "Add vocal events"."""
    if projects.active_project() is None:
        raise HTTPException(409, "Load a project first.")
    name = config.book_name()
    if any(j.kind == "vocal_events" for j in jobs.active_for_book(name)):
        raise HTTPException(409, "Vocal events are being added right now -- change the density when that finishes.")
    try:
        return vocal_events.set_density(config.vault_path(), name, _live_labels(name), req.density)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/characters/{index}/suggest")
def suggest_character_reconsolidation(index: int, reasoning_effort: str = "low"):
    """Re-run consolidation for one character (background job -- a real LLM
    call, not instant) as a suggestion the client applies manually via
    PATCH /api/characters/{index} -- never auto-committed. Feeds the
    age/sex disagreement review modal's "Suggest" action: lets a prompt fix
    benefit an already-extracted character without a full re-extraction.
    """
    name = config.book_name()
    vault = config.vault_path()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    if not (0 <= index < len(characters)):
        raise HTTPException(404, f"No character at index {index}.")
    character_name = characters[index]["name"]

    def run(progress_callback, cancel_event):
        return character_modeling.reconsolidate_character(vault, name, character_name, reasoning_effort=reasoning_effort)

    job_id = _start_job(run, name, kind="reconsolidate")
    return {"job_id": job_id}


@app.get("/api/characters/line-counts")
def character_line_counts():
    """Real per-character speaking tally from already-scene-chunked script
    output -- what cast-tiering's rule is applied against. Returns lines,
    spoken characters and distinct-chapter counts, because the last two are
    what the walk-on filter reads (see classify_cast) and the panel has to
    show the same numbers the decision is made on.
    Synchronous: pure file-glob + counting, no LLM/TTS call.
    """
    name = config.book_name()
    vault = config.vault_path()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    # Returned alongside the tally so the UI can disable "Apply split" for
    # the same reason classify-cast would refuse it (see _chunking_completeness).
    return {**speaker_matching.tally_speaking_lines(vault, name, characters,
                                                   labels=set(_chunked_labels(name))),
            "chunking": _chunking_completeness(name)}


@app.get("/api/characters/new-in-volume")
def characters_new_in_volume(volume: int = None):
    """Which characters first appear in a given book of the series.

    Read-only and LLM-free: it reads `chapters_present` (which Phase B
    derives from each note's own chapter label) against the label->volume
    map, so it inherits whatever extraction has already produced.

    This is information for deciding where to put the cast-tiering
    threshold, NOT a second classification mechanism -- promoting or
    demoting anyone still goes through /api/characters/classify-cast, which
    is deliberately book-wide (a bit player in book 1 who becomes a lead in
    book 2 must be promoted, and only a whole-project tally sees that).
    """
    name = config.book_name()
    vault = config.vault_path()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    characters = json.loads(path.read_text(encoding="utf-8"))

    volumes = _read_volumes(name)
    volume = volume or max((v.get("volume") or 1) for v in volumes)

    text = _book_text_path(name).read_text(encoding="utf-8")
    units = character_modeling.merge_short_chapters(_read_chapters(name), text=text)
    label_volume = {u["label"]: u.get("volume", 1) for u in units}
    volume_labels = {lbl for lbl, v in label_volume.items() if v == volume}

    # Same live-label restriction as in_volume below: a stranded script from an
    # earlier labelling scheme would inflate the totals but not the per-volume
    # counts, making a character look like it speaks outside this volume.
    all_labels = {u["label"] for u in units}
    totals = speaker_matching.tally_speaking_lines(vault, name, characters,
                                                  labels=all_labels)["counts"]
    in_volume = speaker_matching.tally_speaking_lines(vault, name, characters, labels=volume_labels)["counts"]

    rows, stale = [], set()
    for character in characters:
        present = character.get("chapters_present") or []
        known = [label_volume[lbl] for lbl in present if lbl in label_volume]
        stale.update(lbl for lbl in present if lbl not in label_volume)
        if not known:
            continue
        first_volume = min(known)
        if first_volume < volume:
            continue
        cname = character.get("name")
        rows.append({
            "name": cname,
            "aliases": character.get("aliases") or [],
            "first_volume": first_volume,
            "chapters_present": present,
            "line_count_total": totals.get(cname, 0),
            "line_count_in_volume": in_volume.get(cname, 0),
            "voice_mode": character.get("voice_mode"),
            "archetype": character.get("archetype"),
            "has_generated_voice": character.get("voice_seed") is not None,
        })
    rows.sort(key=lambda r: -r["line_count_in_volume"])

    return {
        "volume": volume,
        "volumes": volumes,
        "new_characters": rows,
        # Should always be empty. A non-empty list means some chapters_present
        # value no longer matches any unit label -- i.e. labels moved without
        # the references being migrated, which is the regression this feature
        # is most at risk of.
        "stale_labels": sorted(stale),
    }


def _chunking_completeness(name: str) -> dict:
    """How much of the book is scene-chunked -- the precondition for any
    line-count-based decision.

    Cast tiering is applied against `tally_speaking_lines`, which counts
    only what exists under script/. An unchunked chapter therefore doesn't
    read as "not counted yet", it reads as "this character never speaks" --
    so tiering before chunking finishes silently demotes real characters to
    the shared archetype pool. Measured on a two-book project mid-append: 36
    characters showed 0 lines purely because book 2 wasn't chunked yet.
    """
    try:
        text = _book_text_path(name).read_text(encoding="utf-8")
        chapters = _read_chapters(name)
    except (OSError, HTTPException):
        return {"total": 0, "done": 0, "complete": False}
    units = scene_chunking.phase_4_status(text, chapters, config.vault_path(), name)
    done = sum(1 for u in units if u.get("status") == "done")
    return {"total": len(units), "done": done,
            "pending": [u["unit"] for u in units if u.get("status") != "done"],
            "complete": bool(units) and done == len(units)}


# -- script enhancement passes (user-authored rewrites over chunked scripts) ----

def _chunked_labels(name: str) -> list:
    """Labels of every chapter that actually has a script on disk."""
    text = _book_text_path(name).read_text(encoding="utf-8")
    units = scene_chunking.phase_4_status(text, _read_chapters(name), config.vault_path(), name)
    script_dir = vault.book_dir(config.vault_path(), name) / "script"
    return [u["unit"] for u in units if (script_dir / f"Chapter {u['unit']}.json").is_file()]


class EnhancementPromptRequest(BaseModel):
    text: str
    # "both" reaches every narration; "breeze" only Breeze's (inline vocal
    # events Qwen would read out loud). See script_enhancement.SCOPES.
    scope: str = "both"


def _rewrite_scope(scope: str) -> str:
    if scope not in script_enhancement.SCOPES:
        raise HTTPException(400, f"scope must be one of {', '.join(script_enhancement.SCOPES)}.")
    return scope


class RunEnhancementsRequest(BaseModel):
    # Exposed for the same reason the extract step exposes them: a
    # straightforward find-and-replace-ish instruction runs fine with
    # thinking off and is much faster, while a judgement call ("remove modern
    # idioms while retaining meaning") wants it on.
    model: str | None = None
    reasoning_effort: str = "none"
    force: bool = False  # discard an unreviewed pending result and re-run
    scope: str = "both"  # which layer's prompts run, into which pending set
    # Re-run every covered chapter, even those the pass was already applied
    # to unchanged (script_enhancement.plan) -- e.g. to redo it with thinking.
    all: bool = False


@app.get("/api/enhancements")
def list_enhancements():
    name = config.book_name()
    vault = config.vault_path()
    order = _chunked_labels(name)
    result = script_enhancement.status(vault, name, order)
    # The chapter list drives the span pickers, and each prompt reports how
    # many chapters it currently reaches -- a scoped prompt covering 0 is the
    # thing a user most needs to see, since "no changes" looks identical to
    # "never ran here".
    for prompt in result["prompts"]:
        prompt["covers_chapters"] = sum(1 for lab in order if script_enhancement.covers(prompt, lab, order))
        prompt["stale_span"] = script_enhancement.stale_span(prompt, order)
    return {**result, "chapters": order, "chunking": _chunking_completeness(name)}


@app.post("/api/enhancements")
def add_enhancement(req: EnhancementPromptRequest):
    if not (req.text or "").strip():
        raise HTTPException(400, "A prompt needs some text.")
    name = config.book_name()
    return script_enhancement.add_prompt(config.vault_path(), name, req.text, _rewrite_scope(req.scope))


@app.get("/api/enhancements/import-sources")
def enhancement_import_sources():
    """Every other project's rewrite prompts, for Import (#50): per project
    (its folder name), each prompt's text and scope -- shown before copying,
    since a prompt changes what gets narrated."""
    active = projects.active_project()
    sources = []
    for found in projects.discover(projects.projects_root()):
        path = Path(found["path"])
        if active is not None and path.resolve() == Path(active).resolve():
            continue
        book = projects.book_of(path)
        if not book:
            continue
        prompts = [{"id": p.get("id"), "text": (p.get("text") or "").strip(), "scope": script_enhancement.prompt_scope(p),
                    "enabled": p.get("enabled", True)}
                   for p in script_enhancement.read_prompts(path, book) if (p.get("text") or "").strip() and p.get("id")]
        if prompts:
            sources.append({"project": path.name, "book": book, "prompts": prompts})
    return {"sources": sources}


class ImportPromptsRequest(BaseModel):
    project: str
    ids: list[str]


@app.post("/api/enhancements/import")
def import_enhancements(req: ImportPromptsRequest):
    """Copy the chosen prompts of another project in (script_enhancement.import_prompts)."""
    name = config.book_name()
    source = next((s for s in enhancement_import_sources()["sources"] if s["project"] == req.project), None)
    if source is None:
        raise HTTPException(404, f"No other project named {req.project!r} has rewrite prompts.")
    chosen = [p for p in source["prompts"] if p["id"] in set(req.ids)]
    if not chosen:
        raise HTTPException(400, "None of the chosen prompts is in that project.")
    added = script_enhancement.import_prompts(config.vault_path(), name, chosen, req.project)
    return {"added": len(added), "skipped": len(chosen) - len(added),
            "prompts": script_enhancement.read_prompts(config.vault_path(), name)}


class PatchEnhancementRequest(BaseModel):
    enabled: bool | None = None
    text: str | None = None
    span: dict = None   # {"from": <chapter label>, "to": <chapter label>}; nulls = open-ended
    move: int = None    # -1 promote, +1 demote
    scope: str | None = None


@app.patch("/api/enhancements/{prompt_id}")
def patch_enhancement(prompt_id: str, req: PatchEnhancementRequest):
    name = config.book_name()
    vault = config.vault_path()
    if req.span is not None:
        order = _chunked_labels(name)
        for key in ("from", "to"):
            value = req.span.get(key)
            if value and value not in order:
                raise HTTPException(400, f"Chapter {value!r} isn't one of this book's chapters.")
    changed = False
    if req.enabled is not None:
        changed |= script_enhancement.set_enabled(vault, name, prompt_id, req.enabled)
    if req.move:
        changed |= script_enhancement.move_prompt(vault, name, prompt_id, req.move)
    if req.text is not None or req.span is not None or req.scope is not None:
        changed |= script_enhancement.update_prompt(
            vault, name, prompt_id, text=req.text, span=req.span,
            scope=_rewrite_scope(req.scope) if req.scope is not None else None) is not None
    if not changed:
        raise HTTPException(404, "No such prompt, or nothing to change.")
    return {"prompts": script_enhancement.read_prompts(vault, name)}


@app.post("/api/enhancements/check")
def check_enhancements(req: RunEnhancementsRequest = RunEnhancementsRequest()):
    """Ask the model up front whether it will comply with each prompt.

    Seconds, not a book pass -- and ADVISORY. It never blocks a run: a model
    refusing the *description* of a task it would happily perform is the more
    likely error direction here, and blocking on that would cost the user a
    working prompt. See script_enhancement.check_prompts.
    """
    name = config.book_name()
    vault = config.vault_path()
    if not script_enhancement.read_prompts(vault, name):
        raise HTTPException(400, "No prompts saved -- add one first.")
    with _hold_book(name, f"A job is running for {name!r} -- wait for it to finish first."):
        labels = _chunked_labels(name)
        return {"prompts": script_enhancement.check_prompts(
            vault, name, labels, reasoning_effort=req.reasoning_effort, model=req.model)}


@app.delete("/api/enhancements/{prompt_id}")
def remove_enhancement(prompt_id: str):
    name = config.book_name()
    if not script_enhancement.delete_prompt(config.vault_path(), name, prompt_id):
        raise HTTPException(404, "No such prompt.")
    return {"deleted": prompt_id}


@app.post("/api/enhancements/discard-all")
def discard_enhancements():
    """Delete every prompt AND every derived script, so narration goes back to
    the pristine chunker output. Refused mid-job: the derived scripts are
    narration's input, and pulling them out from under a running render would
    leave half a chapter rendered from enhanced text and half from original.
    """
    name = config.book_name()
    with _hold_book(name, f"A job is running for {name!r} -- wait for it to finish first."):
        return script_enhancement.discard_all(config.vault_path(), name)


@app.get("/api/enhancements/diff")
def enhancement_diff(state: str = "pending", scope: str = "both"):
    if state not in ("pending", "accepted"):
        raise HTTPException(400, "state must be 'pending' or 'accepted'.")
    return script_enhancement.diff(config.vault_path(), config.book_name(), state, scope=_rewrite_scope(scope))


@app.post("/api/enhancements/accept")
def accept_enhancements(scope: str = "both"):
    """Promote the pending rewrite to the live one narration reads.

    Refused mid-job: accepting changes what `_read_script` returns, so a
    render already in flight would produce some chunks from the old text and
    some from the new, in one manifest, with one script hash covering both.
    """
    name = config.book_name()
    with _hold_book(name, f"A job is running for {name!r} -- wait for it to finish first."):
        return script_enhancement.accept(config.vault_path(), name, _rewrite_scope(scope))


@app.post("/api/enhancements/reject")
def reject_enhancements(scope: str = "both"):
    return script_enhancement.reject(config.vault_path(), config.book_name(), _rewrite_scope(scope))


@app.post("/api/enhancements/run")
def run_enhancements(req: RunEnhancementsRequest = RunEnhancementsRequest()):
    """Run every saved prompt as ONE combined pass over every chunked chapter,
    into `pending` for review. Narration is untouched until Accept.

    Refused while chunking is incomplete, for the same reason cast tiering is:
    a chapter with no script yet would silently be left un-rewritten while
    every other chapter got the edit, and nothing downstream would ever say so.
    """
    name = config.book_name()
    vault = config.vault_path()
    scope = _rewrite_scope(req.scope)
    if not [p for p in script_enhancement.read_prompts(vault, name) if script_enhancement.prompt_scope(p) == scope]:
        raise HTTPException(400, f"No {scope!r} prompts saved -- add one first.")
    # Enforced here as well as in the UI: run_all clears patches/pending on
    # entry, so starting a run while an unreviewed result is waiting would
    # destroy it. `force` exists for the deliberate "I know, redo it" case.
    pending = script_enhancement.diff(vault, name, "pending", limit=1, scope=scope)["total"]
    if pending and not req.force:
        raise HTTPException(
            409,
            f"{pending} rewritten line(s) are waiting for review. Accept or Reject them first, "
            "or re-run with force=true to discard them and start over.",
        )
    if req.model and not any(p["id"] == req.model for p in llm.list_presets()):
        raise HTTPException(400, f"Unknown model preset {req.model!r}.")
    chunking = _chunking_completeness(name)
    if not chunking["complete"]:
        raise HTTPException(
            409,
            f"Scene chunking isn't finished ({chunking['done']}/{chunking['total']} chapter(s)). "
            "Chapters without a script would silently be skipped by the rewrite.",
        )
    labels = _chunked_labels(name)
    # Sized from the chosen preset's slot count, same as Phase A. Sequentially
    # this is ~460 calls at ~4s for a two-book vault -- half an hour spent
    # keeping two of three slots idle.
    match = next((p for p in llm.list_presets() if p["id"] == req.model), None) if req.model else None
    workers = (match or {}).get("parallel") or llm.parallel_slots(req.model)

    def run(progress_callback, cancel_event):
        progress_callback({"message": f"Using {workers} parallel worker(s) on {req.model or 'the default preset'}."})
        return script_enhancement.run_all(
            vault, name, labels, progress_callback=progress_callback, cancel_event=cancel_event,
            reasoning_effort=req.reasoning_effort, model=req.model, workers=workers, scope=scope,
            rerun_all=req.all,
        )

    projects.record_stage(projects.active_project(), "enhance",
                          model=req.model, reasoning_effort=req.reasoning_effort)
    return {"job_id": _start_job(run, name, kind="enhance")}


class ClassifyCastRequest(BaseModel):
    # BOTH are required to stay main cast: at least `min_chars` spoken
    # characters AND at least `min_chapters` distinct chapters. Failing
    # either one demotes. See classify_cast.
    #
    # None means "whatever this project last used" -- these are tuned by ear
    # against a live cast, and before they were stored anywhere a reload
    # silently reverted 2000/2 to the defaults and re-tiered the book.
    min_chars: int | None = None
    min_chapters: int | None = None
    # Legacy line-count gate, retired as the primary signal (see classify_cast)
    # but kept so an older client / saved request still classifies the same way.
    # 0 = no line gate, which is the shipped behaviour.
    threshold: int = 0
    # Off by default: an existing archetype assignment is identity, not a
    # preference -- see classify_cast. Set true to deliberately reshuffle.
    reassign_archetypes: bool = False


@app.post("/api/characters/classify-cast")
def classify_cast(req: ClassifyCastRequest):
    """Apply the cast-tiering rule to every non-narrator character:
    line_count >= threshold AND not a walk-on -> voice_mode="individual"
    (archetype cleared); otherwise -> voice_mode="archetype", assigned to the
    nearest (age_bucket, sex) archetype via generic_cast.resolve_archetype,
    round-robining
    same-bucket variants across this one run. Persists one character at a
    time via characters_store.patch_character -- the same staleness-guarded
    path every other batch job already uses (e.g.
    voice_generation.generate_all_neutral_voices) -- rather than one bulk
    rewrite.

    Idempotent -- every run reflects the CURRENT tally + threshold and
    rewrites every non-narrator character's voice_mode, not just
    newly-crossing ones. An archetype a character has ALREADY been assigned
    is preserved rather than recomputed (see below), unless
    `reassign_archetypes` is set.
    """
    name = config.book_name()
    vault = config.vault_path()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    with _hold_book(name, f"A job is already running for {name!r} -- cancel or wait, then reclassify."):
        # Refuse rather than silently mis-tier: an unchunked chapter contributes
        # no lines, which is indistinguishable from a character who never speaks.
        chunking = _chunking_completeness(name)
        if not chunking["complete"]:
            pending = chunking.get("pending") or []
            raise HTTPException(
                409,
                f"Scene chunking isn't finished ({chunking['done']}/{chunking['total']} chapter(s) done). "
                f"Characters in the remaining chapter(s) would count as having zero lines and be demoted to "
                f"supporting cast by mistake. Finish chunking first"
                + (f" -- still pending: {', '.join(pending[:5])}" + (" ..." if len(pending) > 5 else "") if pending else "")
                + ".",
            )

        characters = json.loads(path.read_text(encoding="utf-8"))
        # Resolve the thresholds against the project, then store what was used --
        # these are tuned by ear, and every value the UI does not send back would
        # otherwise revert to the shipped defaults and re-tier the book.
        project = projects.active_project()
        stored = projects.load(project)["cast_tiering"] if project else {"min_chars": 3000, "min_chapters": 2}
        min_chars = req.min_chars if req.min_chars is not None else stored["min_chars"]
        min_chapters = req.min_chapters if req.min_chapters is not None else stored["min_chapters"]
        if project is not None:
            projects.save(project, {"cast_tiering": {"min_chars": min_chars, "min_chapters": min_chapters}})

        tally = speaker_matching.tally_speaking_lines(vault, name, characters,
                                                     labels=set(_chunked_labels(name)))
        counts = tally["counts"]
        char_counts = tally["chars"]
        chapter_counts = tally["chapters"]

        cursor = {}
        applied = []
        with fileio.path_lock(path):
            _backup_characters(path)
        for index, character in enumerate(characters):
            if character["name"] == character_modeling.NARRATOR_NAME:
                continue
            name = character["name"]
            line_count = counts.get(name, 0)
            # Walk-on filter -- the primary tiering signal, replacing the old
            # speaking-LINE threshold. A line count provably cannot distinguish a
            # recurring character from the NPC who haggles for two pages and is
            # never heard again: measured on this book, Hephaestus and The Paladin
            # have exactly the same 38 lines, but Hephaestus speaks 7,639
            # characters across 9 chapters where The Paladin speaks 3,792 in a
            # single one. Lydia ranks 6th by lines and 14th by volume (138 lines
            # averaging 61 chars). Spoken characters answer "how much will I hear
            # this person" and chapter spread answers "will I need to recognise
            # them later"; a bespoke voice is only worth minting when at least one
            # clears its bar. Both are REQUIRED, not alternatives: too little
            # spoken text demotes on its own, and so does appearing in too few
            # chapters however much is said there. An OR would let a character
            # ride on spread alone -- live example, Cam speaks 290 characters
            # total but across 4 chapters, which is not a voice worth minting.
            walk_on = (char_counts.get(name, 0) < min_chars
                       or chapter_counts.get(name, 0) < min_chapters)
            if line_count >= req.threshold and not walk_on:
                fields = {"voice_mode": "individual", "archetype": None}
            else:
                # Keep an archetype a character already has. resolve_archetype
                # round-robins across a bucket's variants using a cursor that
                # advances in ITERATION ORDER, so simply adding characters
                # reshuffles everyone downstream of them -- measured on a real
                # two-book project: 22 already-rendered characters would have
                # been moved to a different archetype voice, changing who they
                # sound like relative to a finished audiobook. The assignment is
                # identity to everything downstream, so it only gets decided
                # once; `reassign_archetypes` forces a fresh spread when that's
                # actually what the user wants.
                keep = character.get("archetype") if character.get("voice_mode") == "archetype" else None
                if req.reassign_archetypes:
                    keep = None
                fields = {"voice_mode": "archetype",
                          "archetype": keep or generic_cast.resolve_archetype(character, cursor)}
            characters_store.patch_character(path, index, character["name"], fields)
            applied.append({"name": name, "line_count": line_count,
                            "char_count": char_counts.get(name, 0),
                            "chapter_count": chapter_counts.get(name, 0),
                            "walk_on": walk_on, **fields})
        return {"applied": applied, "threshold": req.threshold,
                "min_chars": min_chars, "min_chapters": min_chapters,
                "walk_ons": sorted(a["name"] for a in applied if a["walk_on"])}


@app.post("/api/characters/discard-unused-voices")
def discard_unused_voices():
    """Delete individually-generated voices (neutral clip + emotion pack,
    files and TTS registrations) for every character currently on
    voice_mode="archetype" -- the cleanup counterpart to classify-cast, for
    when a lot of individual voices were already generated before a
    tighter threshold was applied.
    """
    name = config.book_name()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet.")

    def run(progress_callback, cancel_event):
        return generic_cast.discard_unused_individual_voices(name, path, progress_callback=progress_callback, cancel_event=cancel_event)

    job_id = _start_job(run, name, kind="discard_voices")
    return {"job_id": job_id}


# -- stage 5d: generic archetype pool -----------------------------------------------------


@app.get("/api/voices/archetypes/status")
def archetype_pool_status():
    """Per-archetype combined status (neutral + 16-emotion pack), for the
    current book (archetypes are duplicated per book, not shared globally
    -- see voice_paths.py). Combined (unlike the real cast's separately-
    staged neutral/emotion-pack status endpoints) because archetype
    generation is one self-contained admin panel, not a staged per-book
    workflow.
    """
    book = config.book_name()
    return {"archetypes": [
        {
            "name": name,
            **{k: v for k, v in generic_cast.ARCHETYPES[name].items() if k != "voice_seed"},
            # The active backend's seed, reflecting a persisted override if one
            # exists, not just the hardcoded default.
            "voice_seed": voice_generation.seed_of(generic_cast.get_archetype(name)),
            "neutral": voice_generation.neutral_voice_status(book, voice_paths.GENERIC_VOICES, generic_cast.get_archetype(name)),
            # Breeze voices have no emotion pack.
            "emotion_pack": (None if voice_generation.is_breeze() else
                             emotion_conversion.emotion_pack_status(book, voice_paths.GENERIC_VOICES, name)),
        }
        for name in generic_cast.ARCHETYPES
    ]}


def _refuse_breeze_pack(stage: str) -> None:
    if stage == "emotion_pack" and voice_generation.is_breeze():
        raise HTTPException(409, "This project is switched to Breeze TTS 2, which has no emotion packs -- "
                                 "it directs each line's delivery instead.")


class ArchetypeBatchGenerateRequest(BaseModel):
    stage: str  # "neutral" | "emotion_pack"


@app.post("/api/voices/archetypes/generate-all")
def generate_all_archetypes(req: ArchetypeBatchGenerateRequest):
    if req.stage not in ("neutral", "emotion_pack"):
        raise HTTPException(400, f"Unknown stage {req.stage!r}.")
    _refuse_breeze_pack(req.stage)
    name = config.book_name()  # job registered under the current book purely for the shared job/SSE mechanism, same looseness as /api/voices/pool/generate

    def run(progress_callback, cancel_event):
        if req.stage == "neutral":
            return generic_cast.generate_all_neutral_voices(name, progress_callback=progress_callback, cancel_event=cancel_event)
        return generic_cast.generate_all_emotion_packs(name, progress_callback=progress_callback, cancel_event=cancel_event)

    job_id = _start_job(run, name, kind="archetype_pool_batch")
    return {"job_id": job_id}


class ArchetypeGenerateRequest(BaseModel):
    name: str
    stage: str  # "neutral" | "emotion_pack"
    seed: int = None  # neutral stage only -- explicit override; omitted on an already-generated archetype means "randomize", see below
    text: str = None  # neutral stage only -- same manual-override fields the main-cast neutral-voice card already has, added here for side-by-side testing (e.g. isolating why some archetypes land wrong-gender regardless of seed)
    temperature: float | None = None   # Qwen
    cfg_scale: float | None = None     # Breeze
    instruct: str | None = None


@app.post("/api/voices/archetypes/generate")
def generate_one_archetype(req: ArchetypeGenerateRequest):
    """Regenerate ONE archetype's neutral clip or emotion pack -- the per-
    archetype counterpart to generate-all, for retrying a single failure
    without redoing all 13.

    Neutral-stage seed handling (the actual fix for the live
    generic_middleage_female_1/_2 stuck-seed bug): an explicit `req.seed`
    always wins and gets persisted as that archetype's new override.
    Otherwise, if the archetype already has a clip (this is an intentional
    Regenerate, not a first-time Generate), a fresh seed is drawn via
    generic_cast.randomize_seed() -- generation is fully deterministic, so
    reusing the same seed on Regenerate can never escape a stuck one. A
    genuinely first-time generation (no clip yet) uses whatever
    get_archetype() currently resolves (a prior override, or the hardcoded
    default) rather than randomizing, so a fresh archetype's very first
    clip isn't needlessly unpredictable.
    """
    if req.name not in generic_cast.ARCHETYPES:
        raise HTTPException(404, f"Unknown archetype {req.name!r}.")
    if req.stage not in ("neutral", "emotion_pack"):
        raise HTTPException(400, f"Unknown stage {req.stage!r}.")
    _refuse_breeze_pack(req.stage)
    book = config.book_name()

    def run(progress_callback, cancel_event):
        if req.stage != "neutral":
            return emotion_conversion.generate_emotion_pack(generic_cast.get_archetype(req.name), book_name=book, category=voice_paths.GENERIC_VOICES, progress_callback=progress_callback, cancel_event=cancel_event)

        if req.seed is not None:
            # Explicit human choice -- use it exactly once, no automatic
            # substitution even if the acoustic gate flags it (the whole
            # point of a manual override is the user gets the final say).
            generic_cast.set_seed_override(req.name, req.seed)
            profile = generic_cast.get_archetype(req.name)
            return voice_generation.generate_neutral_voice(
                profile, generic_cast.all_archetype_profiles(), book_name=book, category=voice_paths.GENERIC_VOICES,
                seed=req.seed, text=req.text, temperature=req.temperature, cfg_scale=req.cfg_scale,
                instruct=req.instruct, progress_callback=progress_callback, cancel_event=cancel_event,
            )

        # No explicit seed -- automatic resolution, so the acoustic gate is
        # allowed to retry with a fresh seed on an implausible result. This
        # is the actual fix for the live generic_middleage_female_1/_2 bug:
        # a Regenerate click used to always reuse the same stuck seed
        # (generation is deterministic) with no way to escape it.
        is_regenerate = voice_generation.resolve_neutral_clip_path(book, voice_paths.GENERIC_VOICES, req.name) is not None
        for attempt in range(1, voice_generation.MAX_ACOUSTIC_RETRIES + 1):
            seed = (generic_cast.randomize_seed(req.name) if is_regenerate or attempt > 1
                    else voice_generation.seed_of(generic_cast.get_archetype(req.name)))
            profile = generic_cast.get_archetype(req.name)
            metadata = voice_generation.generate_neutral_voice(
                profile, generic_cast.all_archetype_profiles(), book_name=book, category=voice_paths.GENERIC_VOICES,
                seed=seed, text=req.text, temperature=req.temperature, cfg_scale=req.cfg_scale,
                instruct=req.instruct, progress_callback=progress_callback, cancel_event=cancel_event,
            )
            if metadata.get("acoustic_check") != "implausible":
                return metadata
            if attempt < voice_generation.MAX_ACOUSTIC_RETRIES:
                progress_callback({"message": f"{req.name}: attempt {attempt}/{voice_generation.MAX_ACOUSTIC_RETRIES} sounded wrong-gender, retrying with a new seed..."})
        progress_callback({"message": f"{req.name}: still implausible after {voice_generation.MAX_ACOUSTIC_RETRIES} attempts -- needs a manual look (try a specific seed)."})
        return metadata

    job_id = _start_job(run, book, kind="archetype_single")
    return {"job_id": job_id}


# -- stage 4: scene chunking -----------------------------------------------------


@app.post("/api/chunking/run")
def run_chunking(reasoning_effort: str = "none", model: str | None = None):
    name = config.book_name()
    projects.record_stage(projects.active_project(), "chunk",
                          model=model, reasoning_effort=reasoning_effort)
    text = _book_text_path(name).read_text(encoding="utf-8")
    detected = _read_chapters(name)
    vault = config.vault_path()

    characters_path = _characters_path(name)
    if not characters_path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    cast = json.loads(characters_path.read_text(encoding="utf-8"))

    # Sized from the chosen preset, same as extract / enrich / rewrite.
    # Units run in parallel here (chunks *within* a unit stay sequential for
    # rolling-tail continuity), so this is the stage's real throughput lever.
    workers = None
    if model:
        match = next((p for p in llm.list_presets() if p["id"] == model), None)
        if match is None:
            raise HTTPException(400, f"Unknown model preset {model!r}.")
        workers = match["parallel"]

    def run(progress_callback, cancel_event):
        if model:
            progress_callback({"message": f"Scene chunking on preset {model!r} ({workers} worker(s)), "
                                          f"thinking={reasoning_effort!r}."})
        return scene_chunking.run_phase_4(
            text, detected, cast, vault, name, progress_callback=progress_callback, cancel_event=cancel_event,
            reasoning_effort=reasoning_effort, model=model, workers=workers,
        )

    job_id = _start_job(run, name, kind="chunk")
    return {"job_id": job_id}


@app.get("/api/speakers/unresolved")
def unresolved_speakers():
    """What a second pass would be asked about, without asking anything.

    Read-only and free -- no LLM call -- so the panel can show the size of the
    problem before anyone spends a run on it. Grouped by label rather than by
    line: a label appearing 11 times is one question, not 11.
    """
    name = config.book_name()
    vault = config.vault_path()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    characters = json.loads(path.read_text(encoding="utf-8"))
    live = set(_chunked_labels(name))
    entries = speaker_resolution.collect_unresolved(vault, name, characters, labels=live)
    total = 0
    for label in live:
        try:
            total += len(json.loads((vault_lib.book_dir(vault, name) / "script" / f"Chapter {label}.json").read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            pass
    return {
        "labels": [{"speaker": e["speaker"], "count": e["count"], "units": e["units"],
                    # A pronoun or bare title ("SHE") means someone else each
                    # time: placed line by line, never given away whole.
                    "generic": e["speaker"].lower().strip() in speaker_matching.GENERIC_ALIASES,
                    "lines": [{"unit": p["unit"], "index": l["index"], "text": l["text"][:240]}
                              for p in e["passages"] for l in p["lines"] if l["marked"]],
                    "passages": len(e["passages"])} for e in entries],
        "label_count": len(entries),
        "passage_count": sum(len(e["passages"]) for e in entries),
        "line_count": sum(e["count"] for e in entries),
        "total_lines": total,
        "chunked_units": len(live),
    }


@app.post("/api/speakers/resolve")
def resolve_speakers(reasoning_effort: str = "low", model: str | None = None, dry_run: bool = True):
    """Second pass over the speaker labels the first chunking pass could not
    resolve -- see lib/speaker_resolution.py for why a wider window is the
    fix rather than a better prompt.

    `dry_run` defaults to TRUE. This pass rewrites speaker attribution in
    finished scripts, and a wrong answer is silent: the audio renders fine and
    is only wrong to the ear, hours later. The default therefore proposes
    rather than writes, and applying is a second, deliberate call.
    """
    name = config.book_name()
    vault = config.vault_path()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet -- run /api/characters/extract first.")
    characters = json.loads(path.read_text(encoding="utf-8"))

    # Restricted to units that currently exist, like every other script reader
    # -- a stranded script from an earlier labelling scheme must not be asked
    # about, and must certainly not be written to.
    live = set(_chunked_labels(name))
    if not live:
        raise HTTPException(400, "Nothing is chunked yet -- this pass reads finished scripts.")
    projects.record_stage(projects.active_project(), "resolve",
                          model=model, reasoning_effort=reasoning_effort)

    # Sized from the chosen preset, same as extract / enrich / chunk. Batches
    # here are independent, so this is straightforward parallelism -- without
    # it the pass ran one batch at a time and left the other slots idle.
    workers = None
    if model:
        match = next((p for p in llm.list_presets() if p["id"] == model), None)
        if match is None:
            raise HTTPException(400, f"Unknown model preset {model!r}.")
        workers = match["parallel"]

    def run(progress_callback, cancel_event):
        progress_callback({"message": f"Speaker resolution over {len(live)} chunked unit(s), "
                                      f"thinking={reasoning_effort!r}"
                                      + (f", preset {model!r} ({workers} worker(s))" if model else "")
                                      + (" -- DRY RUN, nothing will be written." if dry_run else ".")})
        return speaker_resolution.run_pass(
            vault, name, characters, model=model, reasoning_effort=reasoning_effort,
            progress_callback=progress_callback, cancel_event=cancel_event,
            dry_run=dry_run, labels=live, workers=workers,
        )

    job_id = _start_job(run, name, kind="resolve_speakers")
    return {"job_id": job_id, "dry_run": dry_run}


@app.post("/api/speakers/apply")
def apply_speaker_resolutions(req: ApplyResolutionsRequest):
    """Write an approved subset of a dry run's proposal into the scripts.

    Takes the mapping back from the client rather than re-running, so what
    gets written is exactly what a human looked at and approved -- re-running
    could return different answers, which would make the review meaningless.
    Every target is re-checked against the cast here regardless: the mapping
    made a round trip through the browser, and this is the call that writes.
    """
    name = config.book_name()
    vault = config.vault_path()
    path = _characters_path(name)
    if not path.is_file():
        raise HTTPException(400, "No characters.json yet.")
    with _hold_book(name, "A job is running for this book -- wait for it to finish first."):
        characters = json.loads(path.read_text(encoding="utf-8"))
        known = {c.get("name") for c in characters if c.get("name")}
        mapping, reviewed = {}, {}
        for row in req.resolutions:
            if not (isinstance(row, (list, tuple)) and len(row) in (3, 4)):
                raise HTTPException(400, f"Malformed resolution {row!r}; expected [unit, line, name, label].")
            unit, idx, target = row[:3]
            if not isinstance(idx, int):
                raise HTTPException(400, f"Line index must be an integer, got {idx!r}.")
            if target not in known:
                raise HTTPException(400, f"Not in the cast: {target!r}")
            mapping[(str(unit), idx)] = target
            if len(row) == 4:
                reviewed[(str(unit), idx)] = row[3]
        live = set(_chunked_labels(name))
        for unit in {u for u, _ in reviewed}:
            try:
                script = json.loads((vault_lib.book_dir(vault, name) / "script" / f"Chapter {unit}.json").read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                script = []
            for (u, idx), label in reviewed.items():
                if u == unit and not (0 <= idx < len(script) and (script[idx].get("speaker") or "").strip() == label):
                    mapping.pop((u, idx), None)
        changed = speaker_resolution.apply_resolutions(vault, name, mapping, labels=live)
        return {"changed": changed, "applied": len(mapping)}


@app.post("/api/chunking/reset")
def reset_chunking():
    """Wipes <book>/script/'s per-unit output -- the scene-chunking
    equivalent of /api/characters/reset. Leaves chapters/characters.json
    untouched, guarded the same way against racing an in-progress job.
    """
    name = config.book_name()
    vault = config.vault_path()
    with _hold_book(name, f"A job is already running for {name!r} -- cancel or wait for it, then reset."):
        scene_chunking.reset_chunking(vault, name)
        return {"reset": True}


# -- job progress (SSE) -----------------------------------------------------


@app.get("/api/jobs/{job_id}/events")
async def job_events(job_id: str, since: int = 0):
    """SSE stream of a job's progress events. `since` (default 0) replays
    that many events from the start of the job's history before continuing
    live -- a client re-attaching after a page reload just omits it and
    gets the full history plus everything still to come, since jobs.py now
    keeps every event rather than a one-shot queue that a reload could
    silently drain.
    """
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "No such job.")

    async def event_stream():
        async for event in jobs.stream_events(job_id, start_index=since):
            yield f"data: {json.dumps(event)}\n\n"
        final = jobs.get(job_id)
        yield f"event: done\ndata: {json.dumps({'status': final.status, 'error': final.error, 'result': final.result})}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


# -- licences and source ---------------------------------------------------

# AGPL-3.0 section 13: whoever runs a MODIFIED copy for others over a network
# must offer them its source. Both UIs link here so a fork inherits the offer;
# a fork that changes the code should point SOURCE_REPOSITORY at its own.
# Legal/ is the repository's folder in a checkout, and the image's own bundle
# (servers/tools/legal.py) in a release -- whose SOURCE.tar.gz is this exact
# version's source.
LEGAL_DIR = Path(__file__).resolve().parent.parent / "Legal"
SOURCE_REPOSITORY = "https://github.com/KonkTheBonk/AudioHearth"


def _legal_files() -> list[str]:
    if not LEGAL_DIR.is_dir():
        return []
    return sorted(p.relative_to(LEGAL_DIR).as_posix() for p in LEGAL_DIR.rglob("*") if p.is_file())


@app.get("/legal")
def legal_index():
    files = _legal_files()
    esc = html_escape
    repo = f'<a href="{esc(SOURCE_REPOSITORY)}">{esc(SOURCE_REPOSITORY)}</a>'
    if "SOURCE.tar.gz" in files:
        source = ('<a href="/legal/SOURCE.tar.gz">SOURCE.tar.gz</a> is the source of this exact version '
                  '(its commit is named in <a href="/legal/SOURCE_CODE.md">SOURCE_CODE.md</a>). '
                  f'The project lives at {repo}.')
    else:
        source = f'This copy runs from a source checkout. The project lives at {repo}.'
    items = "".join(f'<li><a href="/legal/{esc(f)}">{esc(f)}</a></li>' for f in files) or "<li>No legal files found.</li>"
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Licences and source</title><link rel="stylesheet" href="/ui/fonts/fonts.css">
<style>
:root {{ color-scheme: dark; }}
body {{ margin: 0; padding: 32px 16px; background: #121316; color: #e6e7ea; font: 15px/1.6 Inter, system-ui, sans-serif; }}
main {{ max-width: 760px; margin: 0 auto; }}
a {{ color: #8ab4ff; overflow-wrap: anywhere; }}
li {{ font-family: "JetBrains Mono", monospace; font-size: 13px; }}
</style></head><body><main>
<h1>Licences and source</h1>
<p>AudioHearth's original code is free software under the GNU Affero General Public License,
version 3 or any later version. Third-party code, models and media keep their own terms, listed below.</p>
<h2>Source code</h2><p>{source}</p>
<h2>Files</h2><ul>{items}</ul>
</main></body></html>"""
    return HTMLResponse(page)


@app.get("/legal/{rel:path}")
def legal_file(rel: str):
    root = LEGAL_DIR.resolve()
    target = (LEGAL_DIR / rel).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise HTTPException(404, "No such legal file.")
    if target.name.endswith(".tar.gz"):
        return FileResponse(target, media_type="application/gzip", filename=target.name)
    return FileResponse(target, media_type="text/plain; charset=utf-8")


# -- static frontend -----------------------------------------------------


class _RevalidatedStatic(StaticFiles):
    """Static files every browser must revalidate before reuse.

    The UI is ES modules, and an import cannot carry a ?v= stamp: without
    this, a browser's heuristic cache would keep running an old module beside
    a new one. no-cache still answers from cache on a 304, so a reload costs
    one round trip per file on localhost.
    """
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


@app.get("/")
def index():
    """The UI (web/static/v2/, from local/mockups/audiobook-studio-redesign.html).
    Its files are served from /ui/; the page itself is no-store so a reload
    always gets the current one."""
    html = (STATIC_DIR / "v2" / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/v2")
def index_classic():
    """The classic UI, OFF unless asked for (2026-10-15, issue #30).

    It built its pages from LLM output with ~160 innerHTML assignments, a
    fraction of them escaped -- stored XSS from a crafted ebook. The default
    UI does everything it did, so it is no longer served: it is a developer
    option, AUDIOBOOK_CLASSIC_UI=1 from a checkout or the studio image built
    with --build-arg CLASSIC_UI=1 (the shipped image leaves web/classic/ out).

    When on: served with a cache-busting version on its own asset links (the
    links on disk stay "/static/app.js"; the version is stamped in per request
    from the assets' mtimes), the page itself no-store.
    """
    if not CLASSIC_UI:
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><title>Classic interface</title>"
            "<p>The classic interface is not part of this build. Use the main interface at "
            "<a href=\"/\">/</a>.</p>", status_code=404)
    html = (CLASSIC_DIR / "index.html").read_text(encoding="utf-8")
    version = 0
    for asset in ("app.js", "style.css"):
        try:
            version = max(version, int((CLASSIC_DIR / asset).stat().st_mtime))
        except OSError:
            pass
    for asset in ("app.js", "style.css"):
        html = html.replace(f"/static/{asset}", f"/static/{asset}?v={version}")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


app.mount("/ui", _RevalidatedStatic(directory=STATIC_DIR / "v2"), name="ui")
if CLASSIC_UI:
    app.mount("/static", StaticFiles(directory=CLASSIC_DIR), name="static")
