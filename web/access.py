"""Access control for running this server anywhere but the local machine.

The backend was written for a single trusted operator on localhost and has
no authentication of its own -- every endpoint is reachable by anyone who
can reach the port. That is fine bound to 127.0.0.1 and survivable on a
private LAN/WireGuard, but it is not fine on a public URL, which is what a
Cloudflare tunnel creates. This module is the app-level half of making that
safe; the other half is whatever sits in front of the tunnel. See
DEPLOYMENT.md.

Independent controls, all off by default so a purely local run behaves
exactly as before:

  AUDIOBOOK_READ_ONLY=1
      Reject state-changing requests (POST/PUT/PATCH/DELETE) with 403.
      Fail-closed by verb rather than by an endpoint list: a new mutating
      endpoint added later is blocked automatically, whereas a list would
      silently not cover it. The handful of POSTs that only read are then
      exempted by exact path (READ_ONLY_ALLOWED_POSTS) -- an exemption has
      to be added deliberately, one endpoint at a time, which is the
      property worth keeping.

      It also hides where things live (#35): every absolute path of this
      machine in a JSON response is cut to its last component
      (redact_paths), and the folder pickers' listing is closed
      (READ_ONLY_BLOCKED_GETS).

  Failed logins (password or link) are throttled per client (#36): each
  denial waits DENY_DELAY_S, and MAX_FAILURES inside FAILURE_WINDOW_S get a
  429 before the credentials are checked again.

  AUDIOBOOK_LINK_TOKEN=<random string>
      Secret-link access: the token is the credential and it travels in the
      link you send (https://host/?k=TOKEN). The first request exchanges it
      for a cookie and the app redirects to a clean URL, so nothing is asked
      of the visitor and the token stops showing in the address bar.

      This exists for the actual sharing case: non-technical people giving
      feedback. Any login prompt -- Cloudflare's email + one-time PIN, or a
      browser password dialog -- is where most of them give up. Cloudflare
      Access cannot do zero-friction without also doing zero-authentication
      (only a Bypass policy skips the login screen, and that disables Access
      entirely), so this is the app's own middle ground: one click for them,
      still not world-readable, and revocable by changing the variable.

      Weaker than a password by design -- a link is forwardable and lands in
      chat logs and browser history -- but strictly better than public, and
      the whole audiobook is behind it. Generate one with:
          python -c "import secrets; print(secrets.token_urlsafe(32))"

  AUDIOBOOK_PASSWORD=some-shared-passphrase
      Put HTTP Basic Auth in front of everything, so sharing the app means
      sharing a URL and a password and nothing else. Cloudflare Access has
      no shared-password policy type -- its selectors are all identity-based
      (email, one-time PIN, IdP group, service token, IP, country) -- so
      this is the app's own, and it is what makes "just a password" possible
      at all. Set AUDIOBOOK_USERNAME too if the default ("reader") is not
      wanted; the browser's native prompt asks for both.

      Basic Auth sends the password reversibly encoded, so this is only
      meaningful over HTTPS -- which the tunnel provides. Never expose it
      over plain http.

  AUDIOBOOK_PUBLIC_HOST=audiobook.example.com
      The hostname the tunnel serves. Without it, _require_local_origin
      403s every request that arrives with that Origin, because it only
      accepts loopback/private addresses on port 8000 -- i.e. exposing the
      app would break exactly the seven endpoints that carry the check.

  AUDIOBOOK_ACCESS_LOG=/path/to/visitors.log
      One line per request with the *real* client, for watching a shared
      instance. Uvicorn's own access log records cloudflared's address --
      127.0.0.1 for every visitor alike -- so it cannot answer "who is
      hitting this". Cloudflare puts the origin address in CF-Connecting-IP
      and the country in CF-IPCountry; this reads those. Off unless set.

  AUDIOBOOK_ALLOWED_ROOTS=/path/one:/path/two
      Roots that PATCH /api/config's vault_path/output_dir and the project
      endpoints' paths must stay under. Unset means "the parents of whatever
      is configured right now, plus the configured projects root, plus the
      repo directory", which permits the realistic edit (switch to a sibling
      vault, open a project beside the others) and refuses the dangerous one
      (repoint the vault at $HOME or / and then let POST
      /api/characters/reset delete under it).

Read once at import: these are deployment settings, and a mid-run flip of
READ_ONLY would be a confusing thing to allow over an unauthenticated API.
"""
import base64
import binascii
import hmac
import ipaddress
import os
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

_TRUE = {"1", "true", "yes", "on"}


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUE


READ_ONLY = _flag("AUDIOBOOK_READ_ONLY")
PUBLIC_HOST = (os.environ.get("AUDIOBOOK_PUBLIC_HOST") or "").strip().lower() or None
PASSWORD = os.environ.get("AUDIOBOOK_PASSWORD") or None
USERNAME = os.environ.get("AUDIOBOOK_USERNAME") or "reader"
LINK_TOKEN = os.environ.get("AUDIOBOOK_LINK_TOKEN") or None

ACCESS_LOG_PATH = os.environ.get("AUDIOBOOK_ACCESS_LOG") or None

LINK_COOKIE = "ab_link"
LINK_PARAM = "k"
# Long-lived on purpose: a re-prompt is the friction this mode exists to
# avoid, and the token is revoked by changing the env var, not by expiry.
LINK_COOKIE_MAX_AGE = 90 * 24 * 3600

MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# POSTs that write nothing and start no job: they compute a few CAMPPlus
# embeddings over clips that already exist and return the numbers. POST only
# because the request carries a body (threshold, character index), which is
# also why the verb rule can't tell them apart from the real mutations.
# Kept as exact paths, never prefixes -- a prefix would quietly cover
# whatever gets mounted underneath it later.
#
# Both call seed-vc, so an exempted endpoint is not free: it can occupy the
# GPU briefly. That's accepted here because inspecting a cast without being
# able to check whether two voices collide is most of the value gone.
# Anything that generates audio, calls the LLM, or touches a file stays
# blocked no matter how read-only it looks from the client side.
READ_ONLY_ALLOWED_POSTS = frozenset({
    "/api/voices/neutral/similarity",
    "/api/emotion-pack/check-consistency",
    # Not /api/narration/qc-pass (#37): although it only reads, it is a job
    # that takes the book's lock and decodes every clip, so a link-holder could
    # keep the book busy by clicking again. Visitors read the saved report.
})

READ_ONLY_MESSAGE = (
    "This instance is running in read-only mode -- browsing, playback and "
    "the similarity checks work, but nothing can be generated, edited or deleted."
)


# GETs a read-only visitor has no use for and that only reveal the machine:
# the folder pickers' directory listing (#35).
READ_ONLY_BLOCKED_GETS = frozenset({"/api/browse"})


def blocks(method: str, path: str) -> bool:
    """True if read-only mode should reject this request."""
    if not READ_ONLY:
        return False
    if method not in MUTATING_METHODS:
        return path.rstrip("/") in READ_ONLY_BLOCKED_GETS
    return path.rstrip("/") not in READ_ONLY_ALLOWED_POSTS


# Read-only mode never shows where things live on this machine (#35). Six
# endpoints returned absolute paths -- the home folder, the projects root --
# and describe() keeping them out was undone by its own caller. Redacting the
# JSON of every response, rather than each endpoint, also covers the next one
# that returns a path. A path is a string under one of this machine's own
# top-level folders ("/home/...", "/mnt/..."); "/api/..." and "/ui/..." are
# not, so the interface's URLs are left alone. It becomes its last component,
# which is what the interface shows and compares (a project's folder name).
def _top_level_folders() -> frozenset:
    try:
        return frozenset(entry.name for entry in os.scandir("/") if entry.is_dir(follow_symlinks=False))
    except OSError:
        return frozenset()


_HOST_TOP = _top_level_folders()


def is_host_path(value: str) -> bool:
    if not value.startswith("/") or value.startswith("//"):
        return False
    first = value[1:].split("/", 1)[0]
    return first in _HOST_TOP


def redact_paths(data):
    """`data` (parsed JSON) with every host path cut to its last component."""
    if isinstance(data, dict):
        return {key: redact_paths(value) for key, value in data.items()}
    if isinstance(data, list):
        return [redact_paths(value) for value in data]
    if isinstance(data, str) and is_host_path(data):
        return data.rstrip("/").rsplit("/", 1)[-1] or "/"
    return data


BASIC_REALM = 'Basic realm="AudioHearth", charset="UTF-8"'


def _password_matches(authorization: str | None) -> bool:
    """Validate an HTTP Basic Authorization header against AUDIOBOOK_PASSWORD.

    compare_digest on both fields so a wrong password can't be recovered a
    character at a time from response timing; the username is compared the
    same way for the same reason, and both are compared even once one has
    already failed.
    """
    if PASSWORD is None or not authorization:
        return False
    scheme, _, encoded = authorization.partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    user, sep, supplied = decoded.partition(":")
    if not sep:
        return False
    user_ok = hmac.compare_digest(user.encode("utf-8"), USERNAME.encode("utf-8"))
    pass_ok = hmac.compare_digest(supplied.encode("utf-8"), PASSWORD.encode("utf-8"))
    return user_ok and pass_ok


def _token_matches(candidate: str | None) -> bool:
    if LINK_TOKEN is None or not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), LINK_TOKEN.encode("utf-8"))


# What authenticate() reports back, so the caller doesn't re-derive it.
AUTH_OPEN = "open"          # nothing configured -- the local default
AUTH_OK = "ok"              # already carries a valid credential
AUTH_NEW_LINK = "new-link"  # valid ?k= -- caller should set the cookie
AUTH_DENY = "deny"


def authenticate(authorization: str | None, cookie: str | None, query_token: str | None) -> str:
    """Decide whether a request may proceed, given every credential it carries.

    Any *configured* method is sufficient -- password or link token, not
    both. Configuring neither leaves the app open, which is what a local run
    wants and why this can't just default to deny.

    Deliberately takes plain strings rather than a Request: it keeps this
    module free of the web framework, so it stays directly testable.
    """
    if PASSWORD is None and LINK_TOKEN is None:
        return AUTH_OPEN
    if _password_matches(authorization):
        return AUTH_OK
    if _token_matches(cookie):
        return AUTH_OK
    if _token_matches(query_token):
        return AUTH_NEW_LINK
    return AUTH_DENY


def client_description(headers, fallback_host: str | None) -> str:
    """Who this request is really from, as one compact field.

    Behind cloudflared the socket peer is always 127.0.0.1, so the peer
    address identifies nothing. Cloudflare supplies the origin address in
    CF-Connecting-IP and a two-letter country in CF-IPCountry; when those
    are absent (direct LAN access) this falls back to the peer.

    Both headers are trusted only because nothing but cloudflared can reach
    the port in the intended deployment -- the read-only instance binds
    127.0.0.1. If it is ever bound to a routable address, a client can send
    whatever CF-Connecting-IP it likes and this becomes decorative. That is
    a logging concern, never an authorization one: nothing here feeds a
    permission decision.
    """
    ip = headers.get("cf-connecting-ip") or fallback_host or "?"
    country = headers.get("cf-ipcountry")
    return f"{ip} [{country}]" if country else ip


# Failed logins (#36). The password or link token is the whole boundary, and
# nothing slowed a guesser down. Each denied credential waits DENY_DELAY_S,
# and a client with MAX_FAILURES of them inside FAILURE_WINDOW_S gets a 429
# for any credential BEFORE it is checked -- a lockout that still compared
# them would tell a guesser which guess was right. A success clears the count.
# A request carrying no credential is no guess: never counted, never delayed,
# never a 429 (the desktop app's probe must keep seeing "locked", not a
# stranger on its port).
#
# The client is client_key(): CF-Connecting-IP behind cloudflared, else the
# socket peer. Unlike client_description this feeds a decision, so the same
# caveat matters more: bound to a routable address, a client can vary that
# header to dodge its lockout -- the per-attempt delay still applies.
DENY_DELAY_S = 1.0
MAX_FAILURES = 10
FAILURE_WINDOW_S = 15 * 60
_failures: dict = {}          # client key -> [monotonic times of recent denials]
_failures_lock = threading.Lock()


def client_key(headers, fallback_host: str | None) -> str:
    return headers.get("cf-connecting-ip") or fallback_host or "?"


def _recent(key: str, now: float) -> list:
    times = [t for t in _failures.get(key, []) if now - t < FAILURE_WINDOW_S]
    if times:
        _failures[key] = times
    else:
        _failures.pop(key, None)
    return times


def locked_out(key: str, now: float = None) -> bool:
    """Whether this client has failed too often to be checked at all."""
    now = time.monotonic() if now is None else now
    with _failures_lock:
        return len(_recent(key, now)) >= MAX_FAILURES


def retry_after(key: str, now: float = None) -> int:
    """Seconds until the client's oldest counted failure leaves the window."""
    now = time.monotonic() if now is None else now
    with _failures_lock:
        times = _recent(key, now)
        return max(1, int(FAILURE_WINDOW_S - (now - times[0])) + 1) if times else 1


def record_failure(key: str, now: float = None) -> None:
    now = time.monotonic() if now is None else now
    with _failures_lock:
        _recent(key, now)
        _failures.setdefault(key, []).append(now)
        # A flood of clients must not grow this without bound: drop whole
        # clients whose failures have all aged out.
        if len(_failures) > 10_000:
            for other in list(_failures):
                _recent(other, now)


def clear_failures(key: str) -> None:
    with _failures_lock:
        _failures.pop(key, None)


def deny_with_prompt() -> bool:
    """Whether a rejected request should get a 401 Basic-Auth challenge.

    Only when a password is actually configured. In link-token mode the
    browser prompt would be unanswerable -- there is no password to type --
    so a rejection there is a plain 403 page instead.
    """
    return PASSWORD is not None

_REPO_DIR = Path(__file__).resolve().parent.parent


def _configured_roots() -> list[Path]:
    """Default allowlist: the parent of each currently configured path.

    The parent rather than the path itself so that the ordinary edit --
    pointing the app at a different book vault sitting beside this one --
    still works without anyone having to set an env var. Imported lazily
    (inside the function) because config imports fileio, and access.py is
    imported from server.py before the rest of the app is wired up.
    """
    import config

    roots = [_REPO_DIR]
    cfg = config.load()
    # `vault_path` and `output_dir` are the PRE-PROJECT paths. Once a project
    # is loaded they are inert -- config.vault_path()/output_dir() both come
    # from the project instead -- so leaving them here keeps whatever old
    # location the install used to point at permanently writable, long after
    # anything reads it. On this machine that was an Obsidian vault under
    # $HOME, still an allowed root for every path field with nothing using it.
    keys = ("current_project",) if cfg.get("current_project") else ("vault_path", "output_dir")
    for key in keys:
        value = cfg.get(key)
        if not value:
            continue
        try:
            roots.append(Path(value).expanduser().resolve().parent)
        except OSError:
            pass
    # The projects root is allowed ITSELF, not via its parent: projects live
    # inside it, and its parent is typically a mount point ("/mnt") wide
    # enough to be no allowlist at all. This is also the first-run entry --
    # without it a fresh install cannot create its first project anywhere,
    # because every other root here is derived from paths already configured.
    projects_root = cfg.get("projects_root")
    if projects_root:
        try:
            roots.append(Path(projects_root).expanduser().resolve())
        except OSError:
            pass
    # Deduplicated while keeping order: the projects root and the loaded
    # project's parent are usually the same path, and listing it twice in the
    # "must be inside one of" error message reads like a bug.
    return list(dict.fromkeys(roots))


def allowed_roots() -> list[Path]:
    raw = os.environ.get("AUDIOBOOK_ALLOWED_ROOTS", "").strip()
    if not raw:
        return _configured_roots()
    roots = []
    for part in raw.split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(Path(part).expanduser().resolve())
    return roots or _configured_roots()


def path_restricted() -> bool:
    """Whether the path allowlist applies at all.

    It applies when this instance is reachable by someone who is not sitting
    at the machine -- which is exactly when one of the other controls in this
    module has been turned on. On a purely local run it protects nothing:
    whoever can reach the port can already edit web/config.json in a text
    editor, so the only thing the allowlist achieves is refusing to open a
    project the operator keeps somewhere else on their own disk.

    That was a real dead end. A project living beside the projects root
    rather than inside it became unreachable by the folder picker AND
    undiscoverable by the project list, with no way out of either from the
    UI, because the allowlist is derived from wherever the CURRENTLY loaded
    project happens to sit.

    Every other control here is off by default "so a purely local run behaves
    exactly as before"; this makes the allowlist consistent with that.
    AUDIOBOOK_RESTRICT_PATHS=1 turns it back on for a local run that wants it.
    """
    return bool(READ_ONLY or PASSWORD or LINK_TOKEN) or _flag("AUDIOBOOK_RESTRICT_PATHS")


def host_roots() -> list[Path]:
    """The folders shared with the host when this server runs in a container
    (AUDIOBOOK_HOST_ROOTS, colon-separated; set by ai-tts/compose.studio.yaml).
    Anything else is the container's own filesystem: a project, archive or
    upload written there reports success and is gone at the next `down`."""
    return [Path(p).resolve() for p in (os.environ.get("AUDIOBOOK_HOST_ROOTS") or "").split(":") if p.strip()]


def check_path(value: str, field: str) -> str:
    """Validate a user-supplied absolute path, returning it normalized.

    Raises ValueError with a message meant to be shown to the user. Resolves
    before comparing so `/allowed/../etc` and a symlink pointing out of the
    tree are both caught -- string prefix matching alone catches neither.

    The allowlist half only applies when this instance is exposed; see
    path_restricted(). Normalisation always applies.
    """
    if not value or not value.strip():
        raise ValueError(f"{field} cannot be empty.")
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{field} must be an absolute path.")
    resolved = path.resolve()
    shared = host_roots()
    if shared and not any(resolved == r or r in resolved.parents for r in shared):
        listed = ", ".join(str(r) for r in shared)
        raise ValueError(f"{resolved} is not a folder the Studio container shares with this computer "
                         f"({listed}). Pick a folder inside one of those.")
    if not path_restricted():
        return str(resolved)
    roots = allowed_roots()
    for root in roots:
        if resolved == root or root in resolved.parents:
            return str(resolved)
    listed = ", ".join(str(r) for r in roots)
    raise ValueError(
        f"{field} must be inside one of the allowed roots ({listed}). "
        "Set AUDIOBOOK_ALLOWED_ROOTS to permit somewhere else."
    )


def browse_roots() -> list[str]:
    """Sensible places for a folder picker to start.

    When restricted these are the allowlist, which is the only thing that can
    be opened anyway. When not, they are the real filesystem landmarks --
    home, the drive roots people actually keep libraries on, and "/" last --
    so somebody whose projects live somewhere unanticipated has a way to
    reach them without typing a path.
    """
    if path_restricted():
        return [str(r) for r in allowed_roots()]
    if host_roots():
        # In the container: only what is shared exists for real.
        return [str(r) for r in host_roots() if r.is_dir()]
    seen, roots = set(), []
    def add(candidate):
        try:
            resolved = Path(candidate).expanduser()
            if resolved.is_dir() and str(resolved) not in seen:
                seen.add(str(resolved))
                roots.append(str(resolved))
        except OSError:
            pass
    add(Path.home())
    for parent in ("/mnt", "/media", "/run/media", "/Volumes"):
        base = Path(parent)
        try:
            children = sorted(base.iterdir()) if base.is_dir() else []
        except OSError:
            children = []
        for child in children:
            # One level in: /mnt itself is rarely where anything lives, and
            # /run/media/<user>/<disk> needs two.
            add(child)
            if parent == "/run/media":
                try:
                    for disk in sorted(child.iterdir()):
                        add(disk)
                except OSError:
                    pass
    add("/")
    return roots


def origin_allowed(origin: str, local_port: int) -> bool:
    """True if `origin` may make a state-changing request to this server.

    Accepts loopback/private addresses on `local_port` (the direct-access
    case: localhost, LAN, WireGuard) and, when configured, the public
    hostname over https on its implicit port (the tunnel case -- cloudflared
    terminates TLS and forwards, so the browser's Origin carries the public
    name and no port, never :8000).
    """
    parsed = urlparse(origin)
    host = (parsed.hostname or "").lower()

    if PUBLIC_HOST and host == PUBLIC_HOST:
        return parsed.scheme == "https" and parsed.port in (None, 443)

    if parsed.port != local_port:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_private
    except (ValueError, TypeError):
        return False


def cross_origin_blocked(method: str, origin: str | None, local_port: int) -> bool:
    """True if this looks like a cross-origin state-changing request.

    The threat is narrow and worth stating exactly, because the check reads
    stronger than it is: a cross-origin form POST to a BODYLESS endpoint
    does not trigger a CORS preflight, so any page open in the same browser
    can fire one at a server it can reach. JSON-body endpoints are
    incidentally self-protecting -- a form post cannot set
    Content-Type: application/json, and FastAPI 422s anything else.

    Returns False when no Origin header is present, and that is deliberate:
    a same-origin request may or may not send one depending on browser and
    method, so a missing header proves nothing either way. This is a
    browser-CSRF guard and NOTHING else -- it is not a defence against a
    non-browser client, which simply omits the header. The real protections
    are the read-only gate and a credential.

    Decided here rather than per-endpoint so it covers every route,
    including ones added later. It previously rode on a per-endpoint
    dependency and reached 12 of 42 mutating routes; the 16 bodyless ones it
    missed included discarding generated voice clips, while
    /api/chunking/reset beside them carried it. Nothing separated the two
    sets -- it was drift, which is exactly what a list you have to remember
    to join produces.
    """
    if method not in MUTATING_METHODS or origin is None:
        return False
    return not origin_allowed(origin, local_port)


# Sent on every response (issue #30). The UI builds its pages from LLM output
# over a user-supplied ebook, so markup injected through a missed escape must
# not be able to run: scripts only from this origin's files -- no inline
# <script>, no on*= attributes, no eval. The UI uses none (checked: no inline
# script, no handler attributes, audio via blob: URLs); a change that needs one
# should be rewritten, not answered by loosening this. Inline STYLE stays
# allowed: the templates use style="..." throughout, and CSS cannot run code.
# frame-ancestors: no other page may frame the UI (clickjacking).
SECURITY_HEADERS = {
    "Content-Security-Policy": "; ".join([
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:",
        "media-src 'self' blob:",
        "connect-src 'self'",
        "font-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]),
    # An uploaded cover served back must never be sniffed into HTML.
    "X-Content-Type-Options": "nosniff",
}


def describe() -> dict:
    """What the frontend needs to render the mode. Never includes the
    allowlist contents (local filesystem paths) or anything about the
    password beyond whether one is set -- this is served over the public
    URL."""
    return {
        "read_only": READ_ONLY,
        "public_host": PUBLIC_HOST,
        "password_protected": PASSWORD is not None,
        "link_protected": LINK_TOKEN is not None,
    }
