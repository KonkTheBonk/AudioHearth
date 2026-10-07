"""Stage 5c: give every character in the cast a full 16-emotion pack, by
transplanting the shared generic performance pool (generate_generic_emotion_
pool.py) onto each character's own already-generated neutral anchor
(voice_generation.py) via seed-vc -- generalizing the approach validated
end-to-end on Sir Roger alone (see seed_VC.md, PROJECT_PLAN.md).

Per character:
  1. target  = that character's stage-5 neutral anchor, already on disk.
  2. source  = the 15 non-neutral clips from whichever generic pool matches
     the character's `sex` -- "Generic Female" for sex=="female", "Generic
     Male" otherwise. Any other/unknown sex falls back to the male pool;
     there's no third pool, so this is a default, not a detected fact --
     reported, not silently applied.
  3. One seed-vc /v1/convert batch call converts all 15 at once (one model
     load, not fifteen).
  4. Outputs, plus a copy of the neutral anchor itself, land in the SAME
     per-character folder the neutral anchor already lives in (see
     voice_paths.py) -- one real folder per character holding its whole
     voice, not a separate flat cast_emotions/ tree keyed by bare name.
  5. Each file is registered under voice_paths.registry_name(...), the
     naming convention lib/narration.py's synthesis step now looks for.

Moved here from scripts/voice_pipeline/convert_cast_emotions.py (now a thin
CLI wrapper) so the web backend can import it -- same lib-callable + thin-
CLI-wrapper split voice_enrichment.py/voice_generation.py already use.
"""
import contextlib
import json
import subprocess
import threading
import wave
import time
from collections import deque
from pathlib import Path

import endpoints
import fileio
import resource_monitor
import seed_vc
import tts
import audio_backend
import voice_paths

EMOTIONS = [
    "neutral", "amused", "awe", "contemptuous", "despairing", "fearful",
    "furious", "joyful", "pensive", "sad", "sensual", "surprised",
    "tender", "tense", "triumphant", "weary",
]  # This module's own copy, deliberately: the earlier flat cross-book
   # CAST_ROOT layout that also defined this list has been removed, and the
   # per-book layout in voice_paths.py replaced it.
POOL_EMOTIONS = [e for e in EMOTIONS if e != "neutral"]  # the pool has no "neutral" -- nothing converts onto it

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REFERENCE_TEXTS_PATH = PROJECT_ROOT / "emotion_reference_texts.json"
OUTPUT_ROOT = audio_backend.legacy_root("output")


def _output_root() -> Path:
    """seed-vc's /output on this side: the loaded project's Qwen audio folder
    (seed-vc is Qwen's), or OUTPUT_ROOT with no project loaded."""
    return audio_backend.mount_root("qwen", "output", legacy=OUTPUT_ROOT)

# seed-vc v1 has no equivalent of lib/seed_vc.py's V2_DEFAULTS (that
# constant is v2-specific -- see its own docstring). diffusion_steps
# deliberately overrides the seed-vc server's own v1 default (25, see
# ai-tts/seed-vc/server/app.py's DEFAULT_DIFFUSION_STEPS) to 100, matching
# v2's own step count -- v1 is now this project's default engine, so its
# defaults are chosen for this project's quality bar, not just inherited
# from the server's baseline.
#
# F0 CONDITIONING (2026-08-14). `f0_condition=True` is what actually carries
# the source performance's pitch contour through conversion. Without it,
# between-emotion pitch separation collapsed from the source's 15.39 semitones
# to 1.02, with the residual ordering *inverted* -- furious came out as the
# lowest-pitched emotion of the set. With it: 15.99 st and a +1.00 correlation
# to the source ordering, while CAMPPlus still reports the same speaker (0.812
# vs the 0.70 same-speaker floor). That is the "emotions sound dulled across
# the board" complaint, root-caused. Full detail in seed_VC.md 9.11.
#
# Requires the seed-vc container to run with SEEDVC_ENABLE_F0=1; without it the
# server now returns 400 rather than silently ignoring the parameter.
#
# `auto_f0_adjust=True` after a listening pass on a full chapter. With it OFF,
# between-emotion separation is spectacular (15.99 st, source-matching) but each
# emotion inherits the *source performer's* register, and across a chapter that
# reads as the character turning into someone else when they shout. Confirmed by
# ear first, then measured against this module's own CONSISTENCY_THRESHOLD_DEFAULT
# -- which is the right bar here and stricter than the 0.70 same-speaker floor:
#
#   character      original    F0 auto=False    F0 auto=True
#   Jack Sanguis   0 <0.85     23 <0.85         0 <0.85
#   Oracle         0           13               -
#   Oren           0           32               -
#   Melanie        0            9               -
#
# auto=True pins each clip's mean pitch to the target (register drift +4.84 st
# -> +0.04) and gives up the between-emotion separation, but it does NOT flatten
# the acting *within* a clip: 2.39 st of pitch movement, matching the source
# exactly, against 2.15 for the pre-F0 pipeline. That within-clip gain is the
# real, keepable win here; the between-emotion register spread was never
# affordable at this identity cost.
#
# diffusion_steps 100 -> 15 and inference_cfg_rate 0.7 -> 0.5 from a listening
# pass over 33 conversions spanning steps 5-200 and cfg 0.3-0.7. Every metric
# is flat across that whole range (separation 15.6-17.4, ordering 0.99-1.00,
# speaker similarity 0.77-0.84) -- the only real variables are intelligibility,
# which no metric here can see, and time. 15 steps had the fewest artifacts by
# ear and runs ~6x faster than 100 (1.7s vs 9.6s per clip). Below 10 steps
# speaker similarity starts to slip, so 15 also keeps a margin.
V1_DEFAULTS = {
    "version": "v1",
    "diffusion_steps": 15,
    "inference_cfg_rate": 0.5,
    "length_adjust": 1.0,
    "f0_condition": True,
    "auto_f0_adjust": True,
}
V2_DEFAULTS = {**seed_vc.V2_DEFAULTS, "length_adjust": 1.0}

# The opposite bar from voice_generation.SIMILARITY_THRESHOLD_DEFAULT
# (~0.7, the cross-character same-speaker threshold -- different
# characters scoring ABOVE it is bad). Here every clip is the SAME
# character, so a HIGH pairwise score is the desired outcome and a pair
# falling BELOW this threshold is what gets flagged. 0.85 sits between
# that 0.7 same-speaker floor and the real worst-pair intra-character
# score measured after a validated seed-vc v2 conversion (0.895, see
# seed_VC.md) -- tight enough to catch real drift, with headroom below
# that validated worst case so ordinary variance doesn't false-flag.
CONSISTENCY_THRESHOLD_DEFAULT = 0.85


class NoNeutralAnchorError(ValueError):
    """Raised by the two places that mean exactly "this character has no
    neutral.wav yet".

    Exists because the batch loops used to catch bare `ValueError` around a
    whole `generate_emotion_pack()` call and report every one of them to the
    user as "no neutral anchor yet, skipping". A JSON parse error, a bad
    int(), an unknown emotion name, a library-internal ValueError -- all of
    them came out as advice to generate an anchor that already exists, while
    the real error vanished. Subclasses ValueError so any caller still
    catching that keeps working; the loops now catch this type instead, and
    everything else fails loudly.
    """


class EmotionPoolNotReadyError(RuntimeError):
    """Raised when the shared Generic Male/Female performance pool isn't
    complete on disk for the current book -- see generic_pool.py. Per
    explicit user decision this pool is now regenerated per book (not
    shared globally), so this can legitimately happen on every new book,
    not just once project-wide."""


def _clip_sample_rate(path: Path) -> int | None:
    try:
        with contextlib.closing(wave.open(str(path), "rb")) as w:
            return w.getframerate()
    except Exception:
        return None


def _downsample_to_anchor_rate(clip_path: Path, anchor_path: Path) -> None:
    """Match a converted clip's sample rate to the character's neutral anchor.

    `f0_condition=True` makes seed-vc run its 44.1kHz path (`sr = 22050 if not
    f0_condition else 44100`), so every emotion clip comes back at 44.1kHz
    while the anchors stay at 24kHz. That is not free downstream: qwen3-tts
    builds and caches a clone prompt per voice from the reference audio, and
    doubling every reference took that cache to 12GB and started failing 2MiB
    allocations mid-chapter -- 17 of 220 chunks lost on the first occurrence,
    21 on the second.

    Lossless in practice: measured, the 44.1kHz output carries 0.00% of its
    spectral energy above 12kHz, because the sources and anchors are 24kHz and
    the vocoder does not fabricate a top octave. So this discards nothing and
    halves the footprint (1041MB -> 589MB across the cast).

    Done here rather than as a cleanup pass because a regeneration reintroduced
    the problem twice after being fixed by hand.
    """
    rate = _clip_sample_rate(clip_path)
    anchor_rate = _clip_sample_rate(anchor_path)
    if not rate or not anchor_rate or rate == anchor_rate:
        return
    tmp = clip_path.with_suffix(".resample.wav")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(clip_path), "-ar", str(anchor_rate), str(tmp)],
            check=True, capture_output=True,
        )
        tmp.replace(clip_path)
    except (subprocess.CalledProcessError, OSError):
        tmp.unlink(missing_ok=True)  # leave the 44.1kHz clip rather than lose it


def _pool_for(character: dict) -> str:
    return "Generic Female" if character.get("sex") == "female" else "Generic Male"


def _pool_sources(book_name: str, pool: str) -> tuple:
    """Sorted list of that pool's emotion clip paths on disk (as seed-vc-
    relative strings, i.e. relative to /voices), plus the emotion tag each
    corresponds to in that same order. Simple directory listing now (no
    more "{pool} [{emotion}].wav" bracket-parsing) since the pool's own
    folder already scopes it to one identity -- see voice_paths.py.
    """
    folder = voice_paths.folder(book_name, voice_paths.EMOTION_REFERENCES, pool)
    if not folder.is_dir():
        return [], []
    available = sorted(p.stem for p in folder.glob("*.wav"))
    sources = [voice_paths.registry_name(book_name, voice_paths.EMOTION_REFERENCES, pool, e) + ".wav" for e in available]
    return sources, available


def pool_status(book_name: str) -> dict:
    """Read-only: is this book's generic emotion pool complete? Never
    raises -- feeds a precondition banner in the web UI rather than letting
    a job fail opaquely on a bare assert (the original CLI script's
    behavior).
    """
    expected = set(POOL_EMOTIONS)
    _, male_emotions = _pool_sources(book_name, "Generic Male")
    _, female_emotions = _pool_sources(book_name, "Generic Female")
    male_missing = sorted(expected - set(male_emotions))
    female_missing = sorted(expected - set(female_emotions))
    return {
        "ready": not male_missing and not female_missing,
        "male": {"available": sorted(male_emotions), "missing": male_missing},
        "female": {"available": sorted(female_emotions), "missing": female_missing},
    }


def character_pool(character: dict) -> str:
    return _pool_for(character)


def emotion_pack_status(book_name: str, category: str, character_name: str) -> dict:
    """Filesystem-based, not a live TTS-registry query -- same rationale as
    voice_generation.neutral_voice_status: a momentarily-unreachable TTS
    server must not flip every card to "0/16". Includes a per-emotion
    `clips` list (status + whatever seed-vc parameters actually produced
    it, if recorded) -- feeds the web UI's expanded-card per-emotion rows
    without a second round trip. `neutral`'s metadata is always None: it's
    a plain copy of the character's own anchor, not a seed-vc conversion.
    """
    folder = voice_paths.folder(book_name, category, character_name)
    clips = []
    for emotion in EMOTIONS:
        exists = (folder / f"{emotion}.wav").is_file()
        metadata = None
        if emotion != "neutral":
            meta_path = folder / f"{emotion}.meta.json"
            if meta_path.is_file():
                try:
                    metadata = json.loads(meta_path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    metadata = None
        clips.append({"emotion": emotion, "exists": exists, "metadata": metadata})
    available = [c["emotion"] for c in clips if c["exists"]]
    return {
        "available": available, "missing": [e for e in EMOTIONS if e not in available],
        "count": len(available), "total": len(EMOTIONS), "clips": clips,
    }


def check_character_emotion_consistency(book_name: str, category: str, character_name: str, threshold: float = None) -> dict:
    """Pairwise CAMPPlus similarity across all of ONE character's already-
    generated emotion-pack clips -- the opposite check from
    voice_generation.check_cast_similarity (which flags cross-character
    pairs too similar to each other, since different characters should
    sound different). Here every clip is the SAME character narrating in a
    different emotion, so the desired outcome is a HIGH pairwise score
    throughout, and a pair falling BELOW `threshold` is what gets flagged
    -- an emotion clip whose seed-vc conversion drifted away from the rest
    of that character's identity.

    Only compares clips that actually exist yet (an emotion still at "no
    clip" contributes nothing to compare). Raises seed_vc.SeedVCError if
    the seed-vc container isn't reachable (profile-gated, not always up).
    """
    threshold = CONSISTENCY_THRESHOLD_DEFAULT if threshold is None else threshold
    folder = voice_paths.folder(book_name, category, character_name)
    available = [e for e in EMOTIONS if (folder / f"{e}.wav").is_file()]
    if len(available) < 2:
        return {"threshold": threshold, "pairs": [], "flagged": [], "checked": available}

    names = [voice_paths.registry_name(book_name, category, character_name, e) + ".wav" for e in available]
    raw_pairs = seed_vc.pairwise_similarity(names)
    pairs = [{"a": Path(p["a"]).stem, "b": Path(p["b"]).stem, "score": p["score"]} for p in raw_pairs]
    flagged = sorted((p for p in pairs if p["score"] < threshold), key=lambda p: p["score"])
    return {"threshold": threshold, "pairs": pairs, "flagged": flagged, "checked": available}


def discard_emotion_pack(book_name: str, category: str, character_name: str, *, registered_voices: set = None) -> dict:
    """Delete a character's full emotion pack -- every non-neutral clip in
    its folder and every corresponding TTS registration. Counterpart to
    voice_generation.discard_neutral_voice; call both to fully reclaim a
    character no longer using an individual voice (see generic_cast.py's
    archetype pool). Leaves neutral.wav/neutral.meta.json/
    neutral.reference.txt alone -- that's discard_neutral_voice's job, this
    only touches the emotion pack.

    `registered_voices`, when given, skips the tts.list_voices() round trip
    -- for a batch caller checking many characters, compute this once
    instead of once per character. Safe to call with nothing on disk --
    reports what it actually removed, never raises for "nothing there".
    """
    folder = voice_paths.folder(book_name, category, character_name)
    removed_files = []
    for emotion in POOL_EMOTIONS:
        for path in (folder / f"{emotion}.wav", folder / f"{emotion}.meta.json"):
            if path.is_file():
                path.unlink()
                removed_files.append(path.name)

    if registered_voices is None:
        registered_voices = {v["name"] for v in tts.list_voices()} if tts.is_available() else set()
    unregistered = []
    for emotion in POOL_EMOTIONS:
        voice_name = voice_paths.registry_name(book_name, category, character_name, emotion)
        if voice_name in registered_voices:
            tts.delete_voice(voice_name)
            unregistered.append(voice_name)

    return {"character": character_name, "removed_files": removed_files, "unregistered": unregistered}


def _already_registered(book_name: str, category: str, name: str, emotions: list) -> bool:
    """Whether every emotion (+ neutral) is BOTH on disk AND has a
    .reference.txt sidecar -- checked locally, not via tts.voice_exists().

    voice_exists() only checks for the .wav (see qwen3-tts's engine.py:
    VoiceRegistry.list() globs *.wav only) -- it can't tell a properly
    registered clip apart from one whose .wav exists but was never
    register_voice()'d, which is exactly the state tier 3's rename-then-
    check ordering used to produce for every single emotion clip in every
    pack ever generated (found live: every character had 16/16 .wav but
    only 1/16 .reference.txt -- ICL cloning failed on all 15 real
    emotions). A voice_exists()-based check can never notice or repair
    that state -- the .wav being present is exactly what made it return
    True and skip re-registering in the first place, and tier 1 relying on
    the same check meant it would keep reporting the pack as complete on
    every future run, forever, since the .wav files never went away.
    """
    folder = voice_paths.folder(book_name, category, name)
    return all(
        (folder / f"{e}.wav").is_file() and (folder / f"{e}.reference.txt").is_file()
        for e in ["neutral"] + emotions
    )


def generate_emotion_pack(
    character: dict, *, book_name: str, category: str = voice_paths.MAIN_CHARACTERS, force: bool = False,
    progress_callback=None, cancel_event=None, base_url: str = None,
) -> dict:
    """Generate (or repair/regenerate) one character's 16-emotion pack.

    Three-tier resumability, cheapest first (skipped entirely when
    force=True -- the web UI's "Regenerate all" on an already-complete pack
    needs a real new seed-vc call, not a no-op or a same-bytes re-register):
      1. every file + every registration already present -> no-op.
      2. files present on disk but not registered (e.g. a crash between
         writing the file and calling register_voice) -> re-register from
         the existing files, no new seed-vc call needed.
      3. otherwise -> one seed_vc.convert_batch() call for the pool's 15
         non-neutral emotions, plus a plain file copy for neutral. Not
         resumable *within* this tier -- the 15-clip conversion is one API
         call, so a failure partway redoes the whole character.

    Raises EmotionPoolNotReadyError if the shared pool isn't complete for
    this book, ValueError if this character has no neutral anchor yet.
    """
    name = character["name"]
    pool_info = pool_status(book_name)
    if not pool_info["ready"]:
        raise EmotionPoolNotReadyError(
            f"{book_name}'s shared emotion pool isn't complete -- generate it first (Voice tab)."
        )

    pool = _pool_for(character)
    sources, emotions = _pool_sources(book_name, pool)

    if not force and _already_registered(book_name, category, name, emotions):
        if progress_callback:
            progress_callback({"message": f"{name}: already has a full emotion pack, skipping."})
        return {"character": name, "status": "already", "converted": [], "registered": []}

    folder = voice_paths.folder(book_name, category, name)
    target_path = folder / "neutral.wav"
    if not target_path.is_file():
        raise NoNeutralAnchorError(f"{name} has no neutral anchor yet at {target_path} -- generate that first (Step 3).")

    reference_texts = json.loads(REFERENCE_TEXTS_PATH.read_text(encoding="utf-8"))
    reference_txt_path = folder / "neutral.reference.txt"
    neutral_text = reference_txt_path.read_text(encoding="utf-8").strip() if reference_txt_path.is_file() else ""

    folder.mkdir(parents=True, exist_ok=True)
    resource_monitor.wait_until_llm_unloaded(progress_callback=progress_callback)

    # Tier 2: files already converted on disk but not (all) registered --
    # repair the registry without spending another seed-vc call. Skipped
    # under force=True: existing on-disk files are stale-by-definition (the
    # whole point of forcing is a fresh conversion), not something to keep.
    # Registration gate is local .reference.txt presence, not
    # tts.voice_exists() -- see _already_registered's docstring for why
    # that check can't actually detect (or therefore repair) the missing-
    # reference.txt state this tier exists to fix.
    on_disk = [e for e in emotions if (folder / f"{e}.wav").is_file()]
    if not force and set(on_disk) == set(emotions) and target_path.is_file():
        registered = []
        for emotion in emotions:
            if not (folder / f"{emotion}.reference.txt").is_file():
                voice_name = voice_paths.registry_name(book_name, category, name, emotion)
                tts.register_voice(name=voice_name, audio_path=folder / f"{emotion}.wav", reference_text=reference_texts[emotion])
                registered.append(voice_name)
        neutral_voice_name = voice_paths.registry_name(book_name, category, name, "neutral")
        if not reference_txt_path.is_file():
            tts.register_voice(name=neutral_voice_name, audio_path=target_path, reference_text=neutral_text)
            registered.append(neutral_voice_name)
        if progress_callback:
            progress_callback({"message": f"{name}: files already on disk, repaired {len(registered)} missing registration(s)."})
        return {"character": name, "status": "repaired", "converted": [], "registered": registered}

    # Tier 3: full conversion.
    if progress_callback:
        progress_callback({"message": f"{name} <- {pool} ({len(sources)} clip(s))..."})
    target_registry_name = voice_paths.registry_name(book_name, category, name, "neutral")
    batch_output_path = f"_batch/{target_registry_name}"
    try:
        paths = seed_vc.convert_batch(sources=sources, target=f"{target_registry_name}.wav", output_path=batch_output_path,
                                      base_url=base_url, **V1_DEFAULTS)
    except seed_vc.SeedVCError as e:
        if progress_callback:
            progress_callback({"message": f"{name}: FAILED -- {e}"})
        raise

    converted = []
    registered = []
    for emotion, container_path, source_file in zip(emotions, paths, sources):
        src = _output_root() / Path(container_path).relative_to("/output")
        dst = folder / f"{emotion}.wav"
        src.rename(dst)
        _downsample_to_anchor_rate(dst, target_path)
        converted.append(emotion)
        voice_name = voice_paths.registry_name(book_name, category, name, emotion)
        # Always register, unconditionally -- this clip was just written to
        # disk by the rename above, so a tts.voice_exists() check here
        # would ALWAYS see the .wav as already present and skip
        # register_voice() (the real, confirmed-live bug: every emotion
        # pack ever generated through this path ended up with 16/16 .wav
        # but only neutral's .reference.txt, since register_voice() is the
        # only thing that writes it -- ICL cloning then fails on all 15
        # real emotions). register_voice() is cheap and safe to call every
        # time regardless (overwrites in place, drops the server's cached
        # prompt for this name -- see qwen3-tts's app.py), so there's
        # nothing to gain by guarding it here at all.
        tts.register_voice(name=voice_name, audio_path=dst, reference_text=reference_texts[emotion])
        registered.append(voice_name)
        # Recorded for the web UI's per-emotion regenerate controls -- the
        # batch call always uses V1_DEFAULTS uniformly, so this is exactly
        # what was actually used, not a guess.
        metadata = {**V1_DEFAULTS, "source": source_file, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        fileio.atomic_write_text(folder / f"{emotion}.meta.json", json.dumps(metadata, indent=2, ensure_ascii=False))

    # No copy needed -- target_path (the neutral anchor used as the seed-vc
    # conversion target above) already IS folder/"neutral.wav" under the
    # unified per-character folder layout (voice_paths.py). The old
    # shutil.copyfile call here was a leftover from when the neutral anchor
    # (voice_generation.VOICES_ROOT) and the emotion pack's own folder
    # (CAST_ROOT) were two separate physical files -- now they're the same
    # file, so copying it onto itself always raised shutil.SameFileError,
    # confirmed live on every "Generate all missing" pack run.
    neutral_voice_name = voice_paths.registry_name(book_name, category, name, "neutral")
    if not reference_txt_path.is_file():
        tts.register_voice(name=neutral_voice_name, audio_path=target_path, reference_text=neutral_text)
        registered.append(neutral_voice_name)

    if progress_callback:
        progress_callback({"message": f"{name}: {len(converted)} emotion(s) converted + neutral -- registered."})
    return {"character": name, "status": "generated", "converted": converted, "registered": registered}


def regenerate_emotion_clip(
    character: dict, emotion: str, *, book_name: str, category: str = voice_paths.MAIN_CHARACTERS, version: str = "v1",
    diffusion_steps: int = None, similarity_cfg_rate: float = None, intelligibility_cfg_rate: float = None,
    inference_cfg_rate: float = None, convert_style: bool = None, length_adjust: float = None,
    f0_condition: bool = None, auto_f0_adjust: bool = None, pitch_shift: float = None,
    progress_callback=None, cancel_event=None,
) -> dict:
    """Regenerate ONE (character, emotion) clip with user-tunable seed-vc
    parameters -- unlike generate_emotion_pack's 15-at-once batch call
    (always V1_DEFAULTS uniformly across every emotion), this is a single
    seed_vc.convert_one() call so each of a character's emotions can
    independently use a different engine version and parameters, per the
    web UI's per-clip tuning controls.

    Raises ValueError for an unknown emotion/version or a missing neutral
    anchor, EmotionPoolNotReadyError if this emotion's source clip isn't in
    this book's shared pool yet, seed_vc.SeedVCError if the conversion call
    fails. "neutral" isn't a seed-vc conversion at all (it's a plain copy
    of the character's own anchor) -- rejected here, not silently
    reinterpreted.
    """
    if emotion == "neutral":
        raise ValueError("neutral is a plain copy of the character's own anchor, not a seed-vc conversion -- nothing to regenerate with these parameters.")
    if emotion not in EMOTIONS:
        raise ValueError(f"Unknown emotion {emotion!r} -- expected one of {EMOTIONS}")
    if version not in ("v1", "v2"):
        raise ValueError(f"Unknown seed-vc version {version!r} -- expected 'v1' or 'v2'")

    name = character["name"]
    folder = voice_paths.folder(book_name, category, name)
    target_path = folder / "neutral.wav"
    if not target_path.is_file():
        raise NoNeutralAnchorError(f"{name} has no neutral anchor yet at {target_path} -- generate that first (Step 3).")

    pool = _pool_for(character)
    sources, emotions = _pool_sources(book_name, pool)
    if emotion not in emotions:
        raise EmotionPoolNotReadyError(
            f"{pool} has no {emotion!r} clip in {book_name}'s shared pool yet -- generate it first (Voice tab)."
        )
    source = sources[emotions.index(emotion)]

    if version == "v1":
        params = {
            "version": "v1",
            "diffusion_steps": diffusion_steps if diffusion_steps is not None else V1_DEFAULTS["diffusion_steps"],
            "inference_cfg_rate": inference_cfg_rate if inference_cfg_rate is not None else V1_DEFAULTS["inference_cfg_rate"],
            "length_adjust": length_adjust if length_adjust is not None else V1_DEFAULTS["length_adjust"],
            # v1-only, and only honoured when the seed-vc container runs with
            # SEEDVC_ENABLE_F0=1 -- otherwise the server returns 400 rather
            # than silently ignoring them (it used to ignore, which made a
            # test of f0_condition look like a clean negative result).
            "f0_condition": f0_condition if f0_condition is not None else V1_DEFAULTS["f0_condition"],
            "auto_f0_adjust": auto_f0_adjust if auto_f0_adjust is not None else V1_DEFAULTS["auto_f0_adjust"],
        }
        if pitch_shift:
            params["pitch_shift"] = pitch_shift
    else:
        params = {
            "version": "v2",
            "diffusion_steps": diffusion_steps if diffusion_steps is not None else V2_DEFAULTS["diffusion_steps"],
            "similarity_cfg_rate": similarity_cfg_rate if similarity_cfg_rate is not None else V2_DEFAULTS["similarity_cfg_rate"],
            "intelligibility_cfg_rate": intelligibility_cfg_rate if intelligibility_cfg_rate is not None else V2_DEFAULTS["intelligibility_cfg_rate"],
            "convert_style": convert_style if convert_style is not None else V2_DEFAULTS["convert_style"],
            "length_adjust": length_adjust if length_adjust is not None else V2_DEFAULTS["length_adjust"],
        }

    resource_monitor.wait_until_llm_unloaded(progress_callback=progress_callback)
    folder.mkdir(parents=True, exist_ok=True)

    # Metadata written before the call -- the input config for the clip
    # about to be generated, same convention as voice_generation.py/
    # generic_pool.py (a failed call leaves a record of what was attempted).
    metadata = {**params, "source": source, "generated_at": None}
    fileio.atomic_write_text(folder / f"{emotion}.meta.json", json.dumps(metadata, indent=2, ensure_ascii=False))

    target_registry_name = voice_paths.registry_name(book_name, category, name, "neutral")
    if progress_callback:
        progress_callback({"message": f"{name} [{emotion}] <- {source} ({version})..."})
    try:
        result = seed_vc.convert_one(source=source, target=f"{target_registry_name}.wav", output_path=f"_single/{target_registry_name}_{emotion}", **params)
    except seed_vc.SeedVCError as e:
        if progress_callback:
            progress_callback({"message": f"{name} [{emotion}]: FAILED -- {e}"})
        raise

    container_path = result["clips"][0]["path"]
    src = _output_root() / Path(container_path).relative_to("/output")
    dst = folder / f"{emotion}.wav"
    src.replace(dst)  # overwrite -- this is an explicit regenerate, not a first-time write

    reference_texts = json.loads(REFERENCE_TEXTS_PATH.read_text(encoding="utf-8"))
    voice_name = voice_paths.registry_name(book_name, category, name, emotion)
    # NOT delete-then-register: that was the old convert_cast_emotions.py
    # convention from when the server's registered copy and this project's
    # own copy were two separate files (flat VC2 namespace vs CAST_ROOT).
    # Since this session's path-unification, `voice_name`'s registered path
    # IS `dst` (same bind-mounted file, see voice_paths.py) -- deleting it
    # first unlinks the very file `dst` points at, so the register_voice()
    # call right after has nothing left to read (real, confirmed-live
    # FileNotFoundError on regenerate). register_voice() already overwrites
    # in place and drops the server's cached prompt for this name on its
    # own (confirmed in qwen3-tts's app.py: engine.voices.save() + drop_
    # cached_prompt() every call) -- nothing to delete first anymore.
    tts.register_voice(name=voice_name, audio_path=dst, reference_text=reference_texts[emotion])

    metadata["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    fileio.atomic_write_text(folder / f"{emotion}.meta.json", json.dumps(metadata, indent=2, ensure_ascii=False))
    if progress_callback:
        progress_callback({"message": f"{name} [{emotion}]: regenerated ({version})."})
    return metadata


def seed_vc_pool(progress_callback=None) -> list:
    """The seed-vc servers emotion packs may use right now: every enabled
    `seed_vc` entry in endpoints.json that answers with its F0 stack loaded.

    None is required on its own -- unlike TTS, seed-vc registers nothing, so
    any card can do the work -- but at least one has to be up. F0 is checked
    because packs convert with f0_condition (V1_DEFAULTS), which a server
    started without SEEDVC_ENABLE_F0=1 rejects on every call.
    """
    pool = []
    for url in endpoints.enabled_base_urls("seed_vc"):
        try:
            health = seed_vc.health(url)
        except Exception as e:
            if progress_callback:
                progress_callback({"message": f"seed-vc server {url}: not used for this run -- not answering ({e})."})
            continue
        if health.get("f0_enabled") is False:
            if progress_callback:
                progress_callback({"message": f"seed-vc server {url}: not used -- started without its F0 stack "
                                              f"(SEEDVC_ENABLE_F0=1), which emotion packs need."})
            continue
        pool.append(url)
    if len(pool) > 1 and progress_callback:
        progress_callback({"message": f"Converting on {len(pool)} seed-vc servers: {', '.join(pool)}."})
    return pool


def run_emotion_packs(items: list, *, book_name: str, category: str, noun: str = "characters",
                      progress_callback=None, cancel_event=None) -> dict:
    """Generate the emotion pack of every item in `items`, spread over every
    seed-vc server that is up (issue #9). Shared by the cast and the archetypes.

    One thread per server, each pulling the next item when it is free: one
    pack is one convert_batch call (~50 s on the 4070, ~90 s on the R9700), so
    a pull queue keeps both cards busy without calibrating a split. A server
    that stops answering hands its item back; any other failure is that
    item's, recorded, and the run goes on -- as the one-server loop did.

    Brackets the run with tts.unload_all() / seed_vc.unload_all() ONCE, not
    per item: seed-vc's load is heavy, and reloading it per character would
    be real, avoidable overhead.

    Returns {"generated", "already", "no_anchor", "failed"}: lists of names.
    """
    pool = seed_vc_pool(progress_callback)
    if not pool:
        raise seed_vc.SeedVCError(
            "No seed-vc server is reachable -- start it first (seed-vc Setup on the Voices step)."
        )
    pool_info = pool_status(book_name)
    if not pool_info["ready"]:
        raise EmotionPoolNotReadyError(
            f"{book_name}'s shared emotion pool isn't complete -- generate it first (Voice tab)."
        )

    tts.unload_all()
    queue = deque(enumerate(items, start=1))
    lock = threading.Lock()
    alive = set(pool)
    out = {"generated": [], "already": [], "no_anchor": [], "failed": []}
    state = {"done": 0, "cancelled": False}
    total = len(items)

    def report(event):
        if progress_callback:
            progress_callback(event)

    def worker(url):
        while True:
            with lock:
                if not queue:
                    return
                if cancel_event is not None and cancel_event.is_set():
                    if not state["cancelled"]:
                        report({"message": f"Batch conversion cancelled -- not starting further {noun}."})
                    state["cancelled"] = True
                    return
                i, item = queue.popleft()
            name = item["name"]
            try:
                result = generate_emotion_pack(item, book_name=book_name, category=category,
                                               progress_callback=progress_callback, cancel_event=cancel_event,
                                               base_url=url)
            except NoNeutralAnchorError:
                with lock:
                    out["no_anchor"].append(name)
                    state["done"] += 1
                    report({"message": f"[{i}/{total}] {name}: no neutral anchor yet, skipping.",
                            "current": state["done"], "total": total})
                continue
            except seed_vc.SeedVCError as e:
                with lock:
                    if "Cannot reach" in str(e) and len(alive) > 1:
                        alive.discard(url)
                        queue.appendleft((i, item))
                        report({"message": f"seed-vc server {url} stopped answering -- continuing on "
                                           f"{len(alive)} other(s)."})
                        return
                    out["failed"].append(name)
                    state["done"] += 1
                    report({"current": state["done"], "total": total})
                continue
            with lock:
                out["already" if result["status"] == "already" else "generated"].append(name)
                state["done"] += 1
                report({"current": state["done"], "total": total})

    try:
        if len(pool) == 1:
            worker(pool[0])
        else:
            threads = [threading.Thread(target=worker, args=(url,), daemon=True) for url in pool]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
    finally:
        seed_vc.unload_all()
    return out


def generate_all_emotion_packs(
    characters_path: Path, *, book_name: str, progress_callback=None, cancel_event=None,
) -> dict:
    """Generate every character's emotion pack that doesn't have one yet,
    skipping any character on voice_mode="archetype" -- they use the shared
    generic-cast pool instead and never need an individual pack (see
    generic_cast.py). Spread over every seed-vc server that is up -- see
    run_emotion_packs.

    Returns {"generated": [names], "already": [names], "no_anchor": [names], "failed": [names]}.
    """
    characters = [c for c in json.loads(characters_path.read_text(encoding="utf-8")) if c.get("voice_mode") != "archetype"]
    return run_emotion_packs(characters, book_name=book_name, category=voice_paths.MAIN_CHARACTERS,
                             progress_callback=progress_callback, cancel_event=cancel_event)
