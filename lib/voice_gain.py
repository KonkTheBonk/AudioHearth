"""Per-voice volume: a gain in dB on top of the per-clip levelling (2026-10-08).

Every clip is levelled to the same mean volume (audio_mastering). A voice whose
clips carry their own room -- a "god" designed with heavy reverb -- reaches that
mean partly with its reverb tail, so the words underneath land quieter than
everyone else's. The fix the user chose is a gain per voice, set by ear: it
moves that voice's levelling target (the limiter still holds the peak), so
nothing after it -- assembly, export -- pulls it back.

Stored per project and per audio backend (the trees hold different clips under
the same names), keyed by the voice's FOLDER -- the registry name without its
last segment, `<book>/<category>/<name>` -- so a Qwen character's whole emotion
pack shares one gain:

    "voice_gain": {"breeze": {"Zenith Of Sorcery/main_characters/Marcus King": 4.5}}

Rendered clips are never touched. A chapter takes a changed gain the next time
it is assembled: the gain is part of what narration records a chapter wav was
built from (narration._built_from), so a narration run rebuilds the chapters
whose voices' gains changed, and only those.
"""
import audio_backend
import projects

MIN_DB, MAX_DB, STEP_DB = -12.0, 12.0, 0.5


class GainError(ValueError):
    """Shown to the user as-is."""


def folder(voice_name: str) -> str:
    """The voice a clip name belongs to: `<book>/<category>/<name>`."""
    return str(voice_name or "").rstrip("/").rsplit("/", 1)[0]


def load(project_dir=None, backend: str = None) -> dict:
    """{voice folder: dB} for the project's backend (the loaded project's
    active one by default). Only gains that are not 0."""
    project_dir = project_dir or projects.active_project()
    if project_dir is None:
        return {}
    backend = backend or audio_backend.active(project_dir)
    table = (projects.load(project_dir).get("voice_gain") or {}).get(backend) or {}
    return {k: float(v) for k, v in table.items() if v}


def set_gain(project_dir, backend: str, voice: str, gain_db) -> float:
    """Store one voice's gain (0 removes it). Returns the stored value."""
    audio_backend.validate(backend)
    try:
        gain = round(float(gain_db) / STEP_DB) * STEP_DB
    except (TypeError, ValueError):
        raise GainError("The gain must be a number of dB.")
    if not MIN_DB <= gain <= MAX_DB:
        raise GainError(f"The gain must be between {MIN_DB:g} and +{MAX_DB:g} dB.")
    voice = folder(voice) if voice.count("/") >= 3 else voice.rstrip("/")
    if not voice:
        raise GainError("Which voice?")
    def change(manifest):           # inside the manifest's lock
        every = dict(manifest.get("voice_gain") or {})
        table = dict(every.get(backend) or {})
        if gain:
            table[voice] = gain
        else:
            table.pop(voice, None)
        every[backend] = table
        return {"voice_gain": every}
    projects.save(project_dir, change)
    return gain


def of_clip(voice_name: str, gains: dict) -> float:
    return float(gains.get(folder(voice_name), 0.0))
