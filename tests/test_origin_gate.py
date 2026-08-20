"""Cross-origin gating for state-changing requests.

    .venv/bin/python tests/test_origin_gate.py

The rule moved out of a per-endpoint dependency and into the middleware,
because as a dependency it reached 12 of 42 mutating routes. The 16 bodyless
ones it missed included discarding generated voice clips, while
/api/chunking/reset beside them carried it -- drift, not design.

Two properties are easy to get backwards and are pinned here:

  * A request with NO Origin header passes. A same-origin request may or may
    not send one, so a missing header proves nothing. This is a browser-CSRF
    guard and nothing else -- a non-browser client simply omits the header,
    which is why it is not, and must not be described as, an access control.
  * GET is never blocked, however hostile the Origin looks.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "web"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import access  # noqa: E402

PORT = 8000

CASES = [
    # (method, origin, public_host, expect_blocked, why)
    ("POST", None, None, False, "no Origin -- proves nothing either way, must pass"),
    ("POST", "http://localhost:8000", None, False, "same origin"),
    ("POST", "http://127.0.0.1:8000", None, False, "loopback by IP"),
    ("POST", "http://192.168.1.50:8000", None, False, "LAN"),
    ("POST", "http://10.8.0.2:8000", None, False, "WireGuard"),
    ("POST", "http://evil.example.com", None, True, "public site"),
    ("POST", "http://localhost:9999", None, True, "right host, wrong port"),
    ("POST", "http://8.8.8.8:8000", None, True, "public IP on the right port"),
    ("PATCH", "http://evil.example.com", None, True, "PATCH mutates too"),
    ("DELETE", "http://evil.example.com", None, True, "DELETE mutates too"),
    ("PUT", "http://evil.example.com", None, True, "PUT mutates too"),
    ("GET", "http://evil.example.com", None, False, "GET is never blocked"),
    ("HEAD", "http://evil.example.com", None, False, "HEAD is never blocked"),
    # The tunnel case. cloudflared terminates TLS and forwards, so the
    # browser's Origin is the public name over https with no port -- which
    # every rule above rejects. Without AUDIOBOOK_PUBLIC_HOST, exposing the
    # app breaks every mutating request rather than failing visibly.
    ("POST", "https://audiobook.example.com", None, True, "tunnel host, PUBLIC_HOST unset"),
    ("POST", "https://audiobook.example.com", "audiobook.example.com", False, "tunnel host, configured"),
    ("POST", "http://audiobook.example.com", "audiobook.example.com", True, "configured host but plain http"),
    ("POST", "https://other.example.com", "audiobook.example.com", True, "a different https host"),
]


def main() -> int:
    failures = []
    original = access.PUBLIC_HOST
    try:
        for method, origin, public_host, expected, why in CASES:
            access.PUBLIC_HOST = public_host
            got = access.cross_origin_blocked(method, origin, PORT)
            if got != expected:
                failures.append(f"  {method} {origin!r} (PUBLIC_HOST={public_host!r}): "
                                f"expected blocked={expected}, got {got}  ({why})")
    finally:
        access.PUBLIC_HOST = original

    print(f"{len(CASES) - len(failures)}/{len(CASES)} passed")
    for f in failures:
        print(f)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
