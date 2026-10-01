"""Stage 5b: the shared 15-emotion performance pool (Generic Male/Generic
Female) that stage 5c (emotion_conversion.py) converts onto each real
character's own neutral identity via seed-vc. Per explicit user decision,
regenerated per book (not shared project-wide) as part of this session's
folder restructuring -- see PROJECT_PLAN.md's sixth round and
voice_paths.py for why.

Moved here from scripts/voice_pipeline/generate_generic_emotion_pool.py
(now a thin CLI wrapper) so the web backend can import it too, same
lib-callable + thin-CLI-wrapper split every other stage in this project
uses. Deliberately kept as its own module rather than folded into
emotion_conversion.py: that module's pool_status()/_pool_sources() need
the REAL filenames on disk (used to build the actual seed-vc conversion
source list), whereas this module's status/generation logic is driven by
the fixed 15-emotion taxonomy (what CAN be generated/edited from the web
UI) -- similar in spirit but a genuinely different query, kept separate
rather than forced into one shared function.
"""
import json
import time
from pathlib import Path

import fileio
import resource_monitor
import tts
import voice_instruct
import voice_paths

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REFERENCE_TEXTS_PATH = PROJECT_ROOT / "emotion_reference_texts.json"

GENERIC_IDENTITIES = {
    "Generic Male": {
        "sex": "male", "age_bucket": "middle_aged", "pitch": "medium",
        "characteristics": ["resonant", "mellow"], "seed": 9001,
    },
    "Generic Female": {
        "sex": "female", "age_bucket": "middle_aged", "pitch": "slightly_high",
        "characteristics": ["resonant", "mellow"], "seed": 9002,
    },
}
GENERIC_PERSONALITY = (
    "Even-tempered and adaptable, with no strong distinguishing traits -- "
    "a neutral reference performance, not a specific character."
)
TEMPERATURE_DEFAULT = 0.9 * 0.8

# Excludes "neutral" -- every character already has their own neutral
# anchor (voice_generation.py), which is what seed-vc converts *onto*, so
# there's nothing for a generic neutral performance to do.
EMOTIONS = [e for e in voice_instruct.EMOTION_SCHEMA_FIELDS if e != "neutral"]


def _clip_path(book_name: str, identity_name: str, emotion: str) -> Path:
    return voice_paths.clip_path(book_name, voice_paths.EMOTION_REFERENCES, identity_name, emotion)


def _metadata_path(book_name: str, identity_name: str, emotion: str) -> Path:
    return voice_paths.metadata_path(book_name, voice_paths.EMOTION_REFERENCES, identity_name, emotion)


def _read_metadata(book_name: str, identity_name: str, emotion: str) -> dict | None:
    path = _metadata_path(book_name, identity_name, emotion)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def pool_status(book_name: str) -> dict:
    """Read-only: is this book's generic emotion pool complete? Never
    raises -- feeds a precondition banner in the web UI rather than letting
    a job fail opaquely on a bare assert (the original CLI script's
    behavior).
    """
    result = {"ready": True}
    for identity_name in GENERIC_IDENTITIES:
        available = [e for e in EMOTIONS if _clip_path(book_name, identity_name, e).is_file()]
        missing = [e for e in EMOTIONS if e not in available]
        key = "male" if identity_name == "Generic Male" else "female"
        result[key] = {"available": available, "missing": missing}
        if missing:
            result["ready"] = False
    return result


def pool_clip_status(book_name: str, identity_name: str, emotion: str) -> dict:
    """Per-clip status + the defaults a fresh generation would use --
    mirrors voice_generation.neutral_voice_status's shape/rationale
    (filesystem-based `exists`, live-computed instruct preview even before
    a first generation).
    """
    fields = GENERIC_IDENTITIES[identity_name]
    instruct_preview = voice_instruct.build_schema_instruct(
        sex=fields["sex"], age_bucket=fields["age_bucket"], pitch=fields["pitch"],
        characteristics=fields["characteristics"], personality=GENERIC_PERSONALITY,
        emotion=emotion, is_human=True,
    )
    reference_texts = json.loads(REFERENCE_TEXTS_PATH.read_text(encoding="utf-8"))
    return {
        "identity": identity_name, "emotion": emotion,
        "exists": _clip_path(book_name, identity_name, emotion).is_file(),
        "metadata": _read_metadata(book_name, identity_name, emotion),
        "instruct_preview": instruct_preview,
        "reference_text_default": reference_texts[emotion],
        "temperature_default": TEMPERATURE_DEFAULT,
        "seed_default": fields["seed"],
    }


def generate_pool_clip(
    book_name: str, identity_name: str, emotion: str, *, text: str = None, seed: int = None,
    temperature: float = None, instruct: str = None, progress_callback=None, cancel_event=None,
) -> dict:
    """Generate (or regenerate) one (identity, emotion) clip. Same shape as
    voice_generation.generate_neutral_voice: the metadata sidecar is written
    *before* the TTS call (the input config for the clip about to be
    generated, not a post-hoc record), and an explicit `instruct` override
    bypasses the schema template when given.
    """
    if identity_name not in GENERIC_IDENTITIES:
        raise ValueError(f"Unknown identity {identity_name!r} -- expected one of {list(GENERIC_IDENTITIES)}")
    if emotion not in EMOTIONS:
        raise ValueError(f"Unknown emotion {emotion!r} -- expected one of {EMOTIONS}")
    fields = GENERIC_IDENTITIES[identity_name]
    registry_name = voice_paths.registry_name(book_name, voice_paths.EMOTION_REFERENCES, identity_name, emotion)

    resource_monitor.wait_until_llm_unloaded(progress_callback=progress_callback)

    reference_texts = json.loads(REFERENCE_TEXTS_PATH.read_text(encoding="utf-8"))
    resolved_text = text or reference_texts[emotion]
    resolved_seed = seed if seed is not None else fields["seed"]
    resolved_temperature = temperature if temperature is not None else TEMPERATURE_DEFAULT
    resolved_instruct = instruct or voice_instruct.build_schema_instruct(
        sex=fields["sex"], age_bucket=fields["age_bucket"], pitch=fields["pitch"],
        characteristics=fields["characteristics"], personality=GENERIC_PERSONALITY,
        emotion=emotion, is_human=True,
    )

    metadata = {
        "text": resolved_text, "instruct": resolved_instruct, "seed": resolved_seed,
        "temperature": resolved_temperature, "generated_at": None,
    }
    meta_path = _metadata_path(book_name, identity_name, emotion)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(meta_path, json.dumps(metadata, indent=2, ensure_ascii=False))

    if progress_callback:
        progress_callback({"message": f"Designing {identity_name} [{emotion}]..."})
    tts.design_voice(name=registry_name, text=resolved_text, instruct=resolved_instruct, seed=resolved_seed, temperature=resolved_temperature)

    metadata["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    fileio.atomic_write_text(meta_path, json.dumps(metadata, indent=2, ensure_ascii=False))
    if progress_callback:
        progress_callback({"message": f"{identity_name} [{emotion}]: generated."})
    return metadata


# Same validated value narration.py's BATCH_SIZE uses (real batch=12 dry
# run, ~13.4GB of this card's 16GB at peak) -- kept as its own constant
# rather than importing narration's, since this is a conceptually
# independent workload (voice design, not voice clone) that might need
# separate tuning later, not something to accidentally couple.
BATCH_SIZE = 12


def _generate_pool_clips_batched(
    book_name: str, identity_name: str, emotions: list, *, progress_callback=None, cancel_event=None,
) -> dict:
    """Generate several emotion clips for ONE identity via batched /v1/
    voices/design calls, up to BATCH_SIZE emotions per call. Safe to batch
    because every clip for one identity already shares that identity's
    single fixed seed (GENERIC_IDENTITIES[identity]["seed"]) regardless of
    emotion -- batching doesn't change what seed anything gets, unlike
    main-cast/archetype neutral voices where each character needs its own
    independently-tracked seed (not batched, see PROJECT_PLAN.md).

    Metadata is written before each batch's call (input record, same
    per-clip convention generate_pool_clip uses) and updated with
    generated_at after -- one sidecar file per clip either way, batching
    only changes how many API calls it takes to produce them.
    """
    fields = GENERIC_IDENTITIES[identity_name]
    reference_texts = json.loads(REFERENCE_TEXTS_PATH.read_text(encoding="utf-8"))
    resolved_seed = fields["seed"]
    resolved_temperature = TEMPERATURE_DEFAULT

    generated, failed = [], []
    for start in range(0, len(emotions), BATCH_SIZE):
        if cancel_event is not None and cancel_event.is_set():
            if progress_callback:
                progress_callback({"message": "Batched generation cancelled -- not submitting further batches."})
            break

        batch_emotions = emotions[start:start + BATCH_SIZE]
        registry_names = [voice_paths.registry_name(book_name, voice_paths.EMOTION_REFERENCES, identity_name, e) for e in batch_emotions]
        texts = [reference_texts[e] for e in batch_emotions]
        instructs = [
            voice_instruct.build_schema_instruct(
                sex=fields["sex"], age_bucket=fields["age_bucket"], pitch=fields["pitch"],
                characteristics=fields["characteristics"], personality=GENERIC_PERSONALITY,
                emotion=e, is_human=True,
            )
            for e in batch_emotions
        ]

        meta_entries = []
        for emotion, text, instruct in zip(batch_emotions, texts, instructs):
            metadata = {"text": text, "instruct": instruct, "seed": resolved_seed, "temperature": resolved_temperature, "generated_at": None}
            meta_path = _metadata_path(book_name, identity_name, emotion)
            meta_path.parent.mkdir(parents=True, exist_ok=True)
            fileio.atomic_write_text(meta_path, json.dumps(metadata, indent=2, ensure_ascii=False))
            meta_entries.append((emotion, meta_path, metadata))

        resource_monitor.wait_until_llm_unloaded(progress_callback=progress_callback)
        if progress_callback:
            progress_callback({"message": f"Designing {identity_name} [{', '.join(batch_emotions)}]..."})

        try:
            tts.design_voice(name=registry_names, text=texts, instruct=instructs, seed=resolved_seed, temperature=resolved_temperature)
        except tts.TTSError as e:
            failed.extend(f"{identity_name} [{emotion}]" for emotion, _, _ in meta_entries)
            if progress_callback:
                progress_callback({"message": f"{identity_name} [{', '.join(batch_emotions)}]: FAILED -- {e}"})
            continue

        for emotion, meta_path, metadata in meta_entries:
            metadata["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            fileio.atomic_write_text(meta_path, json.dumps(metadata, indent=2, ensure_ascii=False))
            generated.append(f"{identity_name} [{emotion}]")
        if progress_callback:
            progress_callback({"message": f"{identity_name} [{', '.join(batch_emotions)}]: generated."})

    return {"generated": generated, "failed": failed}


def generate_all_missing_pool_clips(book_name: str, *, progress_callback=None, cancel_event=None) -> dict:
    """Batched per identity (see _generate_pool_clips_batched) over every
    (identity, emotion) pair missing a clip, for this book."""
    tts.require_model("voice_design")
    pairs = [(identity, emotion) for identity in GENERIC_IDENTITIES for emotion in EMOTIONS]
    todo = [(i, e) for i, e in pairs if not _clip_path(book_name, i, e).is_file()]

    if progress_callback:
        progress_callback({
            "message": f"{len(pairs) - len(todo)} already generated, {len(todo)} to generate...",
            "current": 0, "total": len(todo),
        })

    generated, failed = [], []
    for identity_name in GENERIC_IDENTITIES:
        if cancel_event is not None and cancel_event.is_set():
            if progress_callback:
                progress_callback({"message": "Batch generation cancelled -- not starting further identities."})
            break
        identity_todo = [e for i, e in todo if i == identity_name]
        if not identity_todo:
            continue
        result = _generate_pool_clips_batched(
            book_name, identity_name, identity_todo, progress_callback=progress_callback, cancel_event=cancel_event,
        )
        generated.extend(result["generated"])
        failed.extend(result["failed"])
        if progress_callback:
            progress_callback({"current": len(generated) + len(failed), "total": len(todo)})
    return {"generated": generated, "failed": failed}


def resolve_pool_clip_path(book_name: str, identity_name: str, emotion: str) -> Path | None:
    """Path-traversal guarded resolver for the audio-serving endpoint --
    identity_name and emotion are user-controlled query params."""
    if identity_name not in GENERIC_IDENTITIES or emotion not in EMOTIONS:
        return None
    return voice_paths.resolve_clip_path(book_name, voice_paths.EMOTION_REFERENCES, identity_name, emotion)
