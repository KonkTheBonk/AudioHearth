"""HTTP Basic credentials and link tokens support UTF-8 without exceptions."""
import base64
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))

import access  # noqa: E402


def _basic(user: str, password: str) -> str:
    encoded = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


def test_unicode_credentials_and_token_match():
    with patch.object(access, "USERNAME", "lecteuré"), \
            patch.object(access, "PASSWORD", "café"), \
            patch.object(access, "LINK_TOKEN", "café"):
        assert access._password_matches(_basic("lecteuré", "café")) is True
        assert access._token_matches("café") is True


def test_wrong_unicode_credentials_and_token_return_false():
    with patch.object(access, "USERNAME", "reader"), \
            patch.object(access, "PASSWORD", "café"), \
            patch.object(access, "LINK_TOKEN", "café"):
        assert access._password_matches(_basic("reader", "thé")) is False
        assert access._password_matches(_basic("lecteuré", "café")) is False
        assert access._token_matches("thé") is False


def test_ascii_credentials_and_token_still_work():
    with patch.object(access, "USERNAME", "reader"), \
            patch.object(access, "PASSWORD", "coffee"), \
            patch.object(access, "LINK_TOKEN", "secret"):
        assert access._password_matches(_basic("reader", "coffee")) is True
        assert access._password_matches(_basic("reader", "wrong")) is False
        assert access._password_matches(_basic("reader", "café")) is False
        assert access._token_matches("secret") is True
        assert access._token_matches("café") is False


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)
