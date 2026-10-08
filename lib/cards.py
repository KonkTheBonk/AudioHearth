"""The GPUs this install runs model servers on, and which server runs where.

An install made by the desktop app's setup describes its machine in
<state>/cards.json (written with its compose file by
desktop/src/install/compose.js). Without one -- the development machine's
hand-made stack (servers/docker-compose.yaml) -- BUILTIN describes that
machine: an RTX 4070 Ti SUPER and a Radeon AI PRO R9700, the tables
audio_setup and llm_setup held before 2026-10-08.

    {"schema": 1,
     "cards": [{"id": "nvidia0", "label": "RTX 3080 Ti Laptop GPU", "vendor": "nvidia"}],
     "services": [{"kind": "llm", "card": "nvidia0", "service": "llm-nvidia0",
                   "url": "http://llm-nvidia0:8080/v1", "preset": "presets-nvidia0.ini"},
                  {"kind": "tts", "card": "nvidia0", "service": "qwen3-tts-nvidia0",
                   "url": "http://qwen3-tts-nvidia0:8090"}, ...]}

Kinds: llm, tts (Qwen3-TTS), seed_vc, breeze. A service may override `vram`,
`greedy` or (Breeze) `batch`; otherwise they come from VRAM_COST, measured per
vendor. The Qwen PRIMARY -- the one server that registers and designs voices --
is the service marked `"primary": true`, else the first NVIDIA one, else the
first.

Read once, at import: the file changes only when setup is run again, and the
server is restarted after that.
"""
import json
import re

import app_paths

KINDS = ("llm", "tts", "seed_vc", "breeze")

# What a server holds on its card, MiB, by kind and vendor. Measured on the
# development machine (see audio_setup and llm_setup for how).
#   tts:   fixed + per_char x (lines x longest line); the R9700's peaks were
#          erratic because ROCm claims spare memory for workspaces (greedy).
#   llm:   fixed + per_1k x total context / 1000 + per_worker x workers, for
#          Gemma 4 12B QAT Q4_K_XL + MTP draft, q8_0 KV cache.
VRAM_COST = {
    ("tts", "nvidia"): {"fixed": 4247, "per_char": 3.17},
    ("tts", "amd"): {"fixed": 6400, "per_char": 3.17},
    ("seed_vc", "nvidia"): {"fixed": 4137},
    ("seed_vc", "amd"): {"fixed": 5261},
    ("breeze", "nvidia"): {"fixed": 7700},
    ("breeze", "amd"): {"fixed": 7700},
    ("llm", "nvidia"): {"fixed": 7065, "per_1k": 12.96, "per_worker": 221},
    ("llm", "amd"): {"fixed": 7152, "per_1k": 12.69, "per_worker": 227},
}
# One Breeze request = one generate() call: (lines, characters), the server's
# own BREEZE_MAX_BATCH / BREEZE_BATCH_CHARS. 4070 (16 GB): 32 / 8,500, 11.2 GiB
# peak measured at 9,100; R9700 (32 GB): 48 / 11,000.
BREEZE_BATCH = {"nvidia": (32, 8500), "amd": (48, 11000)}

BUILTIN = {
    "schema": 1,
    "cards": [
        {"id": "4070", "label": "RTX 4070 Ti SUPER", "vendor": "nvidia"},
        {"id": "r9700", "label": "Radeon AI PRO R9700", "vendor": "amd"},
    ],
    "services": [
        {"kind": "llm", "card": "4070", "service": "llm-4070", "url": "http://127.0.0.1:8092/v1",
         "preset": "presets-4070.ini"},
        {"kind": "llm", "card": "r9700", "service": "llm-r9700", "url": "http://127.0.0.1:8093/v1",
         "preset": "presets-r9700.ini"},
        {"kind": "tts", "card": "4070", "service": "qwen3-tts", "url": "http://127.0.0.1:8090", "primary": True},
        {"kind": "tts", "card": "r9700", "service": "qwen3-tts-amd", "url": "http://127.0.0.1:8094"},
        {"kind": "seed_vc", "card": "4070", "service": "seed-vc", "url": "http://127.0.0.1:8091"},
        {"kind": "seed_vc", "card": "r9700", "service": "seed-vc-amd", "url": "http://127.0.0.1:8095"},
        {"kind": "breeze", "card": "4070", "service": "breeze-tts", "url": "http://127.0.0.1:7860"},
        {"kind": "breeze", "card": "r9700", "service": "breeze-tts-amd", "url": "http://127.0.0.1:7861"},
    ],
}


class CardsError(ValueError):
    pass


def path():
    return app_paths.state("cards.json")


def load() -> dict:
    """The install's description, or BUILTIN when it has none."""
    p = path()
    if not p.is_file():
        return BUILTIN
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise CardsError(f"{p} is not readable JSON: {e}")
    return data


def resolve(data: dict) -> dict:
    """{kind: (service entry, ...)} with every field filled in, in file order."""
    cards = {c["id"]: c for c in data.get("cards") or []}
    out = {kind: [] for kind in KINDS}
    for s in data.get("services") or []:
        kind, card = s.get("kind"), cards.get(s.get("card"))
        if kind not in out:
            raise CardsError(f"Unknown service kind {kind!r} in {path()}.")
        if card is None:
            raise CardsError(f"Service {s.get('service')!r} names a card {s.get('card')!r} that is not listed.")
        vendor = card["vendor"]
        entry = {"kind": kind, "service": s["service"], "card": card["id"], "label": card["label"],
                 "vendor": vendor, "url": s["url"].rstrip("/"),
                 "vram": dict(s.get("vram") or VRAM_COST[(kind, vendor)]),
                 "greedy": bool(s.get("greedy", vendor == "amd"))}
        if kind == "llm":
            entry["preset"] = s.get("preset") or f"presets-{card['id']}.ini"
        else:
            entry["primary"] = bool(s.get("primary"))
        if kind == "breeze":
            entry["batch"] = tuple(s.get("batch") or BREEZE_BATCH[vendor])
        out[kind].append(entry)
    tts = out["tts"]
    if tts and not any(e["primary"] for e in tts):
        (next((e for e in tts if e["vendor"] == "nvidia"), tts[0]))["primary"] = True
    tts.sort(key=lambda e: not e["primary"])          # primary first: endpoints.json order
    return {kind: tuple(v) for kind, v in out.items()}


SERVICES = resolve(load())


def of(kind: str) -> tuple:
    return SERVICES[kind]


def service_names(*kinds) -> list:
    return [e["service"] for kind in (kinds or KINDS) for e in SERVICES[kind]]


def vendor_of(service: str) -> str | None:
    """The vendor a service name stands for, on any machine: the development
    machine's names (llm-4070, qwen3-tts-amd, ...) or an install's (-nvidia0)."""
    builtin = {c["id"]: c["vendor"] for c in BUILTIN["cards"]}
    for s in BUILTIN["services"]:
        if s["service"] == service:
            return builtin[s["card"]]
    m = re.search(r"-(nvidia|amd)\d+$", service)
    return m.group(1) if m else None


def carry_over(kind: str, stored: dict) -> dict:
    """A project's stored per-card entries ({service: entry}), keyed by THIS
    install's services.

    A project keeps its LLM and TTS setup by service name, and the names
    differ between machines: Zenith was set up as llm-4070 + llm-r9700, an
    install calls the same cards llm-nvidia0 + llm-amd0. An entry under a name
    this install does not have moves to the install's service of the same
    kind on a card of the same vendor -- when that pairing is unambiguous (one
    such entry, one such service). Anything else is left out, and the caller
    gives that card its default; nothing is guessed."""
    current = SERVICES[kind]
    names = {e["service"] for e in current}
    out = {e["service"]: stored[e["service"]] for e in current if e["service"] in stored}
    leftovers = {n: v for n, v in stored.items() if n not in names}
    for vendor in ("nvidia", "amd"):
        targets = [e["service"] for e in current if e["vendor"] == vendor and e["service"] not in out]
        sources = [n for n in leftovers if vendor_of(n) == vendor]
        if len(targets) == 1 and len(sources) == 1:
            out[targets[0]] = leftovers[sources[0]]
    return out


def summary() -> dict:
    """For /api/status: which servers this install has, by kind."""
    return {kind: [{"service": e["service"], "label": e["label"], "vendor": e["vendor"]} for e in SERVICES[kind]]
            for kind in KINDS}
