"""Stage 6: final chapter narration -- reads scene-chunking's per-unit
script JSON, resolves each chunk's speaker to a registered emotion-pack
voice (stage 5c), clones it via the TTS voice-clone endpoint, then
normalizes and concatenates everything into one finished chapter wav.

Moved here from scripts/voice_pipeline/chapter_clone_from_pack.py (now a
thin CLI wrapper), generalized to loop over every chapter in the book with
real hash-checked resumability -- the original script only ever processed
one hardcoded chapter and resumed via a weak positional file-exists check
(f"{i:04d}.wav" -- correct only if the exact same chunk list in the exact
same order gets produced again). See resolve_chapter_units()/
generate_chapter_narration() below for the real per-chunk manifest design.

The emotion lives in *which* reference clip is cloned from, not in an
instruct at clone time -- voice_clone's `instruct` is confirmed inert on
this deployment regardless of what's passed, so it isn't passed at all.
"""
import errlog
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

import audio_backend
import audio_mastering
import character_modeling
import endpoints
import fileio
import pacing
import generic_cast
import projects
import resource_monitor
import script_enhancement
import seed_vc
import text_chunking
import vault
import tts
import voice_packs
import voice_gain
import voice_paths
import workers
from speaker_matching import (FIRST_PERSON_ALIASES, build_alias_index, build_presence,
                              match_speaker)

TEMPERATURE_DEFAULT = 0.9 * 0.8

# scene-chunking's emotion taxonomy has drifted from the registered
# emotion-pack taxonomy at least once in a way with a clear historical
# cause: an older 12-value taxonomy used "urgent" where the current 16-
# value pack uses "tense". resolve_chapter_units() below also has a
# general fallback-to-neutral safety net for any *other* unregistered tag
# (confirmed live and necessary: this project's actual script data
# contains "testy", an LLM-invented tag in neither taxonomy) -- this dict
# only covers the one named, deliberate mapping.
EMOTION_VOICE_ALIASES = {"urgent": "tense"}

# Derived from the same override lib/emotion_conversion.py uses, so the two
# cannot drift -- and so lib/series_migration.py's copy of this path resolves
# identically, which nothing used to enforce (issue #11).
_OUTPUT_ROOT = audio_backend.legacy_root("output") / "narration"
# The TTS server's own /output mount, one level up from _OUTPUT_ROOT --
# _generate_units_batched needs the bare mount root since it also serves
# the dry-run's "_dry_run/..." prefix, a sibling of "narration/...", not a
# child of it.
_OUTPUT_MOUNT_ROOT = _OUTPUT_ROOT.parent


def _mount_root(backend: str = None) -> Path:
    """Where the TTS servers of `backend` (default: the project's) write their
    /output, on this side of the mount: <project>/<backend>/audio, or
    _OUTPUT_MOUNT_ROOT -- which tests patch -- for Qwen with no project loaded
    (audio_backend.mount_root)."""
    backend = audio_backend.resolve(backend)
    return audio_backend.mount_root(backend, "output", legacy=_OUTPUT_MOUNT_ROOT)

# Hard cap on items per batch. This is a ceiling, not the real budget --
# BATCH_CHAR_BUDGET below is what actually decides batch composition,
# because cost tracks text length, not item count. 12 short chunks fit
# comfortably; 12 long ones do not.
BATCH_SIZE = 12

# Below this many chapters with pending work, the batch runner uses the plain
# chapter-by-chapter loop. Pooling only pays when pending work is sparse and
# scattered across voices; on a first render each chapter fills its own
# batches already, and pooling would add a staging copy per clip for nothing.
POOLED_MIN_CHAPTERS = 3

# The real batching budget, in "padded characters": count * longest item
# in the batch (batched generation pads every sequence to the longest, so
# that product -- not the sum of the texts -- is what the card pays for).
#
# Measured on a fresh container against this chapter's own longest real
# chunks (299 chars each -- the chapter's max), one call per row, peak
# sampled during generation (scratchpad/calibrate.py; full write-up in
# TTS_SETUP.md "Batched narration OOM on a 16GB card"):
#
#   items   count*maxlen   peak MiB
#       4          1,196      6,642
#       6          1,794      8,010
#       8          2,392      9,200
#      10          2,990     10,534
#      12          3,588     12,030   <- flat BATCH_SIZE=12 landed here
#      14          4,186     12,500
#
# Near-linear in count*maxlen: MiB ~= 3,951 + 2.25 * (count * maxlen).
# Production OOMed reporting 12.98 GiB in use, which is exactly where the
# 12-item row sits once the desktop and other services take their ~2.2GB
# of the 16GB card -- the flat item count was the whole bug.
#
# 2,400 puts the worst case (a full batch of 299-char chunks) at ~9.4GB,
# clear of the ~13GB zone where failures start, while still allowing a
# full 12 items whenever the text is typical (this chapter's median chunk
# is 114 chars: 12 * 114 = 1,368, comfortably inside).
#
# All measurements above are FLAT across repeated calls -- nothing
# accumulates, and /v1/unload correctly returns the card to ~312 MiB. An
# earlier theory recorded here (an unbounded _clone_prompts cache driving
# unbounded growth) was measured and disproved: eight distinct voices cost
# +46 MiB total, ~6 MiB each.
BATCH_CHAR_BUDGET = 2400

# Backstop only, not the primary mechanism (that's the budget above). A
# proactive unload can't create room for a batch that legitimately needs
# more than exists, but it does keep the allocator's retained high-water
# mark from stacking on top of an already-large batch.
#
# Was 10240, chosen back when flat batch=12 peaked at 12,030 MiB and an
# early warning well below that was worth having. Length budgeting made
# that stale: budgeted batches settle at 10.3-11.3 GiB (measured live --
# 10300, 10812, 11150, 11348), i.e. permanently just above the old line,
# so the check fired after *every* batch and each unload cost a full model
# reload (~5-6s against 14-19s of actual work).
#
# Deliberately set above the ~12.98 GiB where OOMs were actually observed,
# so this is now a genuine last resort rather than a per-batch tax. That
# does mean it will rarely fire before an OOM does -- accepted, because
# the real protection is BATCH_CHAR_BUDGET keeping a batch affordable in
# the first place, with _synthesize_batch_with_backoff's split-and-retry
# (which unloads unconditionally on a single-item OOM) as the recovery
# path when something still slips through.
VRAM_UNLOAD_THRESHOLD_MIB = 14336


class ChapterNotReadyError(RuntimeError):
    """Raised when a chapter's script doesn't exist yet, or is still on the
    pre-`emotion`-field schema (needs a scene-chunking re-run) -- neither
    is something this stage can fix on its own."""


def _presence(book_name: str, characters: list, script_dir: Path = None) -> dict:
    """The presence map the speaker gate is allowed to use.

    Phase A's `chapters_present` ALONE is incomplete -- measured at 9 of 46
    characters on a real book speaking in a chapter it never recorded -- so it
    has to be enriched with the exact speaker matches found in the script
    itself (speaker_matching.build_presence's second argument).

    Narration was the only module building it without the script. That made it
    the strictest reader of the same data: it refused matches every other stage
    accepted, dropped those lines silently, and -- worse -- the "Auto-assign
    fallback voices" button could not repair them, because the reader behind
    that button passes the script and therefore did not consider them unmatched
    at all. Found live: 7 lines reported as skipped that auto-assign saw as 2.

    Derived from the default vault when no script_dir is given, so a caller
    that forgets gets the CORRECT map rather than the incomplete one. The
    incomplete one is not a cheaper approximation -- it is a different answer.
    """
    if script_dir is None:
        script_dir = vault.book_dir(vault.default_vault(), book_name) / "script"
    return build_presence(characters, script_dir)


def _script_path(vault_path: Path, book_name: str, label: str) -> Path:
    return vault.book_dir(vault_path, book_name) / "script" / f"Chapter {label}.json"


def _narration_dir(vault_path: Path, book_name: str) -> Path:
    """Manifests, chapter wavs and the accepted flags -- in the active backend's
    audio tree (audio_backend.narration_dir), not among the book's notes."""
    return audio_backend.narration_dir(vault_path, book_name)


def _manifest_path(vault_path: Path, book_name: str, label: str) -> Path:
    return _narration_dir(vault_path, book_name) / f"Chapter {label}.manifest.json"


def _chapter_wav_path(vault_path: Path, book_name: str, label: str) -> Path:
    return _narration_dir(vault_path, book_name) / f"Chapter {label}.wav"


def _place_chapter_wav(built: Path, chapter_wav: Path) -> None:
    """Put a freshly assembled chapter in narration/ by MOVING it (#52). It was
    copied -- every finished chapter existed twice on disk (2.94 GB of 28 on
    one book), and read_bytes() held the whole file in memory to do it. On one
    filesystem the move is a rename; across two, a streamed copy. Through a
    temp name, so a reader never meets a half-written chapter."""
    chapter_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp = chapter_wav.with_name(f".{chapter_wav.name}.tmp")
    shutil.move(str(built), str(tmp))
    os.replace(tmp, chapter_wav)


def remove_chapter_copies(trees: list) -> int:
    """Delete the assembly copies (`_full_chapter.wav`) left beside the
    rendered clips of chapters whose narration/ wav exists -- what books
    assembled before #52 still hold. `trees`: [(narration dir, rendered-chunk
    dir)] of every backend (series_migration._audio_trees). Returns bytes freed."""
    freed = 0
    for narration, clips in trees:
        if not clips.is_dir():
            continue
        for leftover in clips.glob("*/_full_chapter.wav"):
            if (narration / f"Chapter {leftover.parent.name}.wav").is_file():
                try:
                    size = leftover.stat().st_size
                    leftover.unlink()
                    freed += size
                except OSError:
                    pass
    return freed


def _local_output_dir(book_name: str, label: str) -> Path:
    return _mount_root() / "narration" / book_name / label


def resolve_chapter_audio_path(vault_path: Path, book_name: str, label: str) -> Path | None:
    """Resolve a safe, existing path to one chapter's finished narration
    wav, or None if it doesn't exist or the resolved path escapes the
    narration directory -- `label` is a user-controlled query param on the
    serving endpoint, same path-traversal guard convention as
    voice_generation.resolve_neutral_clip_path.
    """
    root = _narration_dir(vault_path, book_name).resolve()
    candidate = (root / f"Chapter {label}.wav").resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    return candidate


_VOICE_FP_CACHE = {}


def voice_fingerprint(voice_name: str) -> str:
    """Identifies the CLIP a voice name currently points at, not just the name.

    `_hash_chunk` covers text, voice name, seed and temperature -- everything
    that decides what to ask the TTS server for, and nothing about what the
    reference clip actually contains. Regenerating a character's emotion pack
    writes new audio under the same registry name at the same seed, so every
    hash input is unchanged and every rendered chunk is silently reused. The
    chapter keeps the voice you just replaced, with no error, no status change
    and no progress message.

    Fingerprints the metadata sidecar's CONTENT rather than its mtime: the
    sidecar records `generated_at` plus the conversion parameters (version,
    diffusion_steps, cfg rates, f0 settings), so this changes when the clip is
    regenerated AND when it is regenerated with different settings, while a
    plain file copy or a backup restore leaves it alone. Falls back to the
    wav's size+mtime when no sidecar exists, and to "" when the clip is
    missing -- an unknown fingerprint must not invalidate anything, since the
    voice being absent is already reported separately as a blocked chunk.

    Cached, because a chapter asks for the same handful of voices hundreds
    of times -- but only for as long as the files it was computed from are
    unchanged. The cache used to be trusted until the process ended, so a
    voice regenerated between two renders in one server process kept its old
    fingerprint and every clip made with the replaced voice was reused
    (issue #29). A stat per call is what that costs; the hash is redone only
    when the sidecar or the wav changed.
    """
    # Keyed by the tree as well as the name: both backends use the same
    # registry names for different clips.
    root = voice_paths.root()
    key = (str(root), voice_name)
    meta = root / f"{voice_name}.meta.json"
    wav = root / f"{voice_name}.wav"
    try:
        source = meta if meta.is_file() else wav if wav.is_file() else None
        stat = source.stat() if source else None
    except OSError:
        source = stat = None
    signature = (str(source), stat.st_size, stat.st_mtime_ns) if stat else None
    cached = _VOICE_FP_CACHE.get(key)
    if cached and cached[0] == signature:
        return cached[1]
    fingerprint = ""
    try:
        if source is meta:
            fingerprint = hashlib.sha256(meta.read_bytes()).hexdigest()[:16]
        elif source is wav:
            fingerprint = hashlib.sha256(f"{stat.st_size}:{int(stat.st_mtime)}".encode()).hexdigest()[:16]
    except OSError:
        fingerprint = ""
    _VOICE_FP_CACHE[key] = (signature, fingerprint)
    return fingerprint


def reset_voice_fingerprints() -> None:
    """Drop the cache. Not needed for correctness any more (an entry is only
    used while its files are unchanged); a project or backend switch still
    calls it so the cache doesn't keep entries for a tree no longer in use."""
    _VOICE_FP_CACHE.clear()


def reusable_prior(entries, units: list) -> dict:
    """{chunk hash: rendered index} for prior manifest entries that may still
    be reused, keyed by content hash.

    Beyond "status is done", an entry is only reusable if the voice it was
    rendered with still has the same fingerprint. An entry with NO recorded
    fingerprint is grandfathered in: every chunk rendered before this existed
    has none, and refusing to reuse them would invalidate the whole book's
    audio to fix a bug that has not actually bitten it yet. The trade is
    explicit -- old chunks keep the old (possibly wrong) behaviour, and
    everything rendered from now on is checked properly.
    """
    current = {}
    for unit in units:
        name = unit.get("voice_name")
        if name and name not in current:
            current[name] = voice_fingerprint(name)

    by_hash = {}
    for entry in entries:
        if entry.get("status") != "done" or not entry.get("hash"):
            continue
        recorded = entry.get("voice_fp")
        if recorded and entry.get("voice_name") and current.get(entry["voice_name"], recorded) != recorded:
            continue  # the voice has been regenerated since this clip was made
        by_hash.setdefault(entry["hash"], entry["index"])
    return by_hash


def _same_voice(entry: dict) -> bool:
    """A rendered entry's voice is still the clip it was made with (the rule
    reusable_prior applies). Both render paths first reuse a clip that kept
    its position and hash -- and that check never asked, so a redesigned
    voice's lines were reused in the OLD voice on every render; only clips
    that had moved went through reusable_prior (issue #29's fix covered half
    of the reuse; found 2026-10-08 on two chapters of a redesigned character)."""
    recorded, name = entry.get("voice_fp"), entry.get("voice_name")
    return not (recorded and name and voice_fingerprint(name) != recorded)


def _hash_chunk(text: str, voice_name: str, seed, temperature: float) -> str:
    payload = f"{text}|{voice_name}|{seed}|{temperature}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _unit_hash(unit: dict) -> str:
    """The content hash of what a unit asks the TTS server for.

    A Qwen unit hashes exactly as it always has (_hash_chunk), so no rendered
    Qwen chunk changes identity. A Breeze unit (it carries `instruction`, None
    for a plain clone) hashes its direction and cfg as well: the same words in
    the same voice, directed differently, are different audio -- and changing
    the project's direction cfg must re-render the directed lines, and only
    those."""
    if "instruction" not in unit:
        return _hash_chunk(unit["text"], unit["voice_name"], unit["seed"], unit["temperature"])
    payload = (f"breeze|{unit['text']}|{unit['voice_name']}|{unit['seed']}|"
               f"{unit.get('instruction') or ''}|{unit.get('cfg') or ''}")
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _qwen_tts_vram_mib() -> float | None:
    """Live VRAM (MiB) attributed specifically to the qwen3-tts container's
    own process, isolated from seed-vc/host apps sharing the same GPU --
    same technique (nvidia-smi --query-compute-apps, cross-referenced
    against the process's own cmdline for the ":8090" port it binds) used
    manually earlier this session to separate qwen3-tts's real footprint
    from everything else on the card. Returns None if the container isn't
    reachable via nvidia-smi right now (e.g. currently unloaded/idle) --
    "unknown," not "zero," so a caller doesn't mistake a query failure for
    an empty GPU.
    """
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return None
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 2:
            continue
        pid, mib = parts
        try:
            # /proc/[pid]/cmdline separates argv entries with NUL bytes, not
            # spaces -- "--port" and "8090" are two separate null-terminated
            # strings on disk, so "--port 8090" (with a literal space) never
            # matched here, silently. Confirmed live: this made the whole
            # function return None on every call, which meant the VRAM-
            # threshold proactive-unload check below never fired at all.
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").replace("\x00", " ")
        except OSError:
            continue
        if ":8090" in cmdline or "--port 8090" in cmdline:
            try:
                return float(mib)
            except ValueError:
                return None
    return None


def _vram_is_measured(base_url: str = None) -> bool:
    """Whether `_qwen_tts_vram_mib()` describes the server at `base_url`.

    It reads nvidia-smi for the process listening on 8090 inside its container,
    which is the PRIMARY server (`endpoints.base_url("tts")`, the CUDA one on
    the 4070). Every TTS container listens on 8090 internally, so the reading
    cannot be matched to any other backend -- and the R9700's ROCm server is
    invisible to nvidia-smi anyway. Applying the 4070's number to it would
    unload a healthy server for another card's pressure, so for every other
    backend the answer is "unknown": it runs on BATCH_CHAR_BUDGET and the OOM
    split-and-retry alone, which is what does the real work here regardless
    (see VRAM_UNLOAD_THRESHOLD_MIB).
    """
    return base_url is None or base_url == tts._resolve()


def tts_pool(progress_callback=None) -> list:
    """The TTS servers narration may use right now, primary first.

    Every enabled `tts` entry in endpoints.json. The PRIMARY is required --
    its failure is raised exactly as before, because it is also the server
    that registers and designs voices. Every other entry is optional: one that
    is down, lacks the Base model, or is bound to a different project is
    skipped with a message, never fatal, so an extra card can only add speed.

    "Bound to a different project" is checked by voice count. Podman binds a
    container's mounts at creation (lib/tts_mounts.py), so an extra server
    created before a project switch still serves the OLD project's voices --
    and would write its clips into the old project's audio folder, where the
    rename into this chapter's directory then fails chunk by chunk.
    """
    def report(message):
        if progress_callback:
            progress_callback({"message": message})

    urls = endpoints.enabled_base_urls("tts")
    primary = urls[0]
    tts.unload(base_url=primary)
    tts.require_model("base", base_url=primary)
    pool = [primary]
    extras = urls[1:]
    if not extras:
        return pool
    expected = len(tts.list_voices(base_url=primary))
    for url in extras:
        try:
            # A worker's mirror is a cache filled per request (workers.prepare),
            # not the project: its count says nothing about which project it serves.
            serving = expected if workers.for_url(url) else len(tts.list_voices(base_url=url))
            if serving != expected:
                report(f"TTS server {url}: serving {serving} voice(s) against the primary's {expected} -- "
                       f"it is bound to a different project. Not using it; recreate it to include it.")
                continue
            tts.unload(base_url=url)
            tts.require_model("base", base_url=url)
        except tts.TTSError as e:
            report(f"TTS server {url}: not used for this run -- {e}")
            continue
        pool.append(url)
    if len(pool) > 1:
        report(f"Narrating on {len(pool)} TTS servers: {', '.join(pool)}.")
    return pool


def _batch_limits() -> dict:
    """{server url: (max lines, char budget)} from the project's TTS Setup.
    Imported late: audio_setup imports this module for its defaults. Any
    failure means the defaults, which is what narration always used."""
    try:
        import audio_setup
        return audio_setup.batch_limits()
    except Exception:
        return {}


def _prepare_narration(progress_callback=None) -> list:
    """Hand the card(s) to the TTS model and return the servers to narrate on.

    Shared by the single-chapter and the pooled "Generate all" paths. The
    pooled path used to do its own shorter version, which skipped the LLM wait
    (#62): a run started straight after a rewrite pass or chunking then
    narrated with the LLM still resident on the 4070 -- the OOM-partway,
    "partial but sounds complete" failure.
    """
    resource_monitor.wait_until_llm_unloaded(progress_callback=progress_callback)
    if audio_backend.active() == "breeze":
        # No seed-vc in a Breeze project (its servers are stopped), and no
        # per-voice prompt cache to budget unloads against.
        import breeze_narration
        return breeze_narration.pool(progress_callback)
    # seed-vc too, not just the LLM. It idle-unloads on its own after
    # SEEDVC_IDLE_UNLOAD_SECONDS, but a narration run started right after a
    # seed_vc step lands inside that window with both models resident --
    # which on a 16GB card means qwen3-tts OOMs partway through and the
    # chapter comes out "partial" while sounding complete. Seen three times
    # in one session once SEEDVC_ENABLE_F0 made seed-vc's footprint bigger
    # (21 of 220 chunks lost on the last occasion). Best-effort: an
    # unreachable seed-vc is not a reason to refuse to narrate.
    try:
        seed_vc.unload_all()
    except Exception:
        pass
    pool = tts_pool(progress_callback)
    _reset_unload_budget()  # one runaway-triggered unload allowed per chapter, per server
    return pool


def _is_oom_error(message: str) -> bool:
    # "Out of GPU memory" is the server's own 507 wrapper and covers ROCm too:
    # torch raises the same OutOfMemoryError there, worded "HIP out of memory".
    return "Out of GPU memory" in message or "CUDA out of memory" in message or "HIP out of memory" in message


def _is_unreachable_error(message: str) -> bool:
    return "Cannot reach" in message


def _warn(message: str, unit: dict = None, batch: list = None, **context) -> None:
    """Record something narration RECOVERED from -- a runaway that came back
    clean on a retry, a batch split after running out of memory, a server that
    restarted or stopped answering -- in the project's error log, as kind
    "narration_warning".

    None of these cost any audio, so the manifest never shows them; they used
    to exist only in the job's live console, which lives in the app's memory
    and is gone after a restart. Kept because they are how a voice or a line
    that keeps causing trouble gets noticed after a long run. Units carry
    `label` and `chunk` (their chapter and real index -- the pooled run
    renumbers `index`) once they are queued for rendering.
    """
    if unit is not None:
        context = {"label": unit.get("label"), "chunk": unit.get("chunk", unit.get("index")),
                   "character": unit.get("character"), "voice": unit.get("voice_name"),
                   "chars": len(unit.get("text") or ""), **context}
    if batch:
        context = {"labels": sorted({u.get("label") for u in batch if u.get("label")}),
                   "batch_size": len(batch), **context}
    errlog.record("narration_warning", message, **context)


# Calibrated against every already-generated clip in this book -- 3,130 of
# them, real durations measured with ffprobe against their own source text
# (scratchpad/calibrate_ratio.py, fit_affine.py, margin.py).
#
# Duration is AFFINE in text length, not proportional: there's a fixed
# overhead per clip (leading/trailing silence, a beat before delivery) that
# dominates short lines. Measured seconds-per-character across real clips:
#
#   p50   0.0597 s/char        'Ah!'        3 chars ->  1.4s  (0.48 s/char)
#   p90   0.0799 s/char        'Why?'       4 chars ->  1.1s
#   p99   0.1758 s/char        'Ummmm….'    7 chars ->  2.6s
#   max   0.4795 s/char
#
# A per-character *ratio* test cannot work here, and the first version of
# this code got that wrong: the one confirmed runaway sits at 0.1385
# s/char, which is BELOW the p99 of perfectly good clips. Every ratio
# threshold that catches it also condemns 73+ real ones -- short
# exclamations, and LitRPG stat blocks like "(0/100)" repeated six times,
# which legitimately take ~26s for 259 characters because each one is read
# aloud as "zero out of one hundred".
#
# The affine cap below clears ALL 3,130 known-good clips (none reaches even
# 0.90x of it) while still bounding a non-terminating generation.
#
# BASE RAISED 4.0 -> 6.0 after re-measuring on the full corpus (8,292 clips,
# both books, joined to their source text from the retained per-chunk wavs).
# Still zero false positives at 4.0 -- but the margin was not evenly spread,
# and it was thinnest exactly where a false positive is unrecoverable:
#
#     chars     worst observed duration / cap
#               base 4.0   base 6.0
#      1-9         0.60      0.42
#     10-19        0.83      0.62
#     20-39        0.88      0.67   <- 'Did you say something?' 22ch/5.67s = 0.883
#     40-79        0.80      0.68
#    160-299       0.83      0.78
#
# A 22-char line sitting at 0.883 is 0.017 away from being called a runaway,
# and _repair_runaway_unit gives up on anything under two sentences -- which
# a 22-char line always is. So the cheapest failure mode in the whole system
# was: one slightly-slow short line, flagged, unrepairable, marked failed.
# The fixed 4.0s overhead was simply too tight once per-char cost stops
# mattering, which is the same "duration is affine" fact this block opens
# with, applied to its own constant.
#
# Detection is unaffected: a runaway never terminates on its own, so it runs
# into whatever cap exists. The only cost is generation budget on lines that
# were going to fail anyway -- a 20-char line's ceiling moves 74 -> 98 audio
# tokens, about two seconds.
# Lower edge of the model's working window, enforced at chunking time by
# letting a stub absorb across an emotion boundary (never a speaker one) --
# see text_chunking.chunk_script_lines. 0 = off.
#
# Measured effect at 50 on the live book: 17,378 -> 16,295 chunks (6.2%
# fewer synthesis calls), and chunks under 50 chars 4,664 (26.8%) -> 3,362
# (20.6%). Now the project default, on a 3-1 forced-choice listening verdict
# over four merge sites; the one site that lost was an artifact of the first
# implementation merging in-loop and leaving a stub behind, which the
# _absorb_stubs post-pass cannot do by construction.
#
# What flipping this actually costs, stated precisely because the obvious
# guess is wrong: it does NOT invalidate a rendered chapter's manifest.
# _script_content_hash is computed over the script LINES, which chunking
# never touches, so chapter_status's fast path still matches and every
# already-rendered chapter keeps reporting "done". The cost lands only if
# such a chapter is REGENERATED -- reuse is gated per chunk on
# _hash_chunk(text, ...), and moved boundaries change the text, so nearly
# the whole chapter re-synthesizes instead of reusing.
#
# So: book 2 adopts the window for free, and re-rendering an already-
# validated book-1 chapter under it is a deliberate choice, not an accident.
# Set to 0 for a run that must reproduce book 1's existing boundaries:
#
#     AUDIOBOOK_MIN_CHUNK_CHARS=0 uvicorn ...
DEFAULT_MIN_CHUNK_CHARS = 50


def min_chunk_chars() -> int:
    """The floor in force right now: env -> the loaded project -> 50.

    Resolved at CALL time and stored per project, because it is the single
    setting that silently invalidates a finished render -- move it and every
    chunk hash moves with it. A project reopened a year later has to narrate
    at the width that produced it, and a module constant read at import
    cannot know which project that is.

    Env still wins, so a deliberate one-off experiment is not quietly
    overridden by what the project remembers.
    """
    override = (os.environ.get("AUDIOBOOK_MIN_CHUNK_CHARS") or "").strip()
    if override:
        try:
            return int(override)
        except ValueError:
            pass
    project = projects.active_project()
    if project is not None:
        stored = projects.load(project)["narration"].get("min_chunk_chars")
        if isinstance(stored, int):
            return stored
    return DEFAULT_MIN_CHUNK_CHARS

_CAP_BASE_SECONDS = 6.0
_CAP_SECONDS_PER_CHAR = 0.11
_AUDIO_TOKENS_PER_SECOND = 12
# Only a clip that ran all the way INTO its cap is a runaway: that means
# generation never reached a stop condition on its own. Real clips top out
# below 0.90x (measured: zero of 3,130 at or above it); the confirmed
# runaway lands at 0.96x. Clean separation, margin on both sides.
_RUNAWAY_CAP_FRACTION = 0.90


def _cap_seconds(text: str) -> float:
    return _CAP_BASE_SECONDS + _CAP_SECONDS_PER_CHAR * len(text)


def _token_cap(text: str) -> int:
    """A hard ceiling on generated audio tokens for one line.

    Without this a line can generate forever. Confirmed live and
    deterministically (chapter 8.02-9.01, chunk 157): a specific 259-char
    line never terminates -- identical failure on four different seeds, so
    it is not a sampling accident that a retry can dodge -- and because
    generation is batched, that one line keeps its entire batch running,
    climbing VRAM until the card OOMs and taking every innocent line in
    the batch down with it. That single line is what produced the "27
    chunks failed" runs, the 527-second batches, and the memory climb that
    looked convincingly like a leak.
    """
    return int(_cap_seconds(text) * _AUDIO_TOKENS_PER_SECOND)


def _is_runaway(text: str, duration: float) -> bool:
    """Whether a returned clip is a runaway rather than real speech.

    The test is "did it run into its cap", not "is it longer than a model
    predicts". That distinction is the whole point: a stat block reads
    slowly but still *finishes on its own*, while a runaway only stops
    because the cap stopped it. Measured over 3,130 real clips, no
    legitimate one gets within 0.90x of its cap and the confirmed runaway
    sits at 0.96x.

    Validated against every clip in this book -- the earlier
    expected-duration heuristic this replaced flagged four good clips
    ('Ah, ah!', 'Did you say something?', a slow narration line, and a
    "(0/100)"-heavy stat block), and three of those are single sentences
    that _repair_runaway_unit cannot split, so they would have been marked
    failed rather than kept.
    """
    if duration is None:
        return False
    return duration >= _cap_seconds(text) * _RUNAWAY_CAP_FRACTION


def _is_timeout_error(message: str) -> bool:
    # Same remedy as an OOM: confirmed live, a request that runs long
    # enough to blow through tts.TIMEOUT's 900s read timeout is a symptom
    # of VRAM pressure slowing generation down, not a dead server (the
    # container's own /health kept responding the whole time). tts._post
    # gives this its own "timed out waiting for" message specifically so
    # it's distinguishable here from a genuinely unreachable container.
    return "timed out waiting for the TTS server" in message


# One model unload per chapter PER TTS SERVER, at most. An unload drops the
# clone-prompt cache for EVERY voice, so the rest of the chapter pays the
# rebuild cost -- a chapter with several runaways would otherwise thrash the
# model and slow every remaining chunk. Per server because each one has its own
# cache and its own model: a runaway on one card says nothing about the other,
# and one shared flag would let the first server's unload spend the second's.
_UNLOAD_BUDGET = set()          # backends that have spent their unload
_UNLOAD_BUDGET_LOCK = threading.Lock()


def _reset_unload_budget() -> None:
    """Called once per chapter by generate_chapter_narration. Resetting here
    rather than keying off the unit is deliberate: units carry no chapter
    label, so a key taken from them would be None for every chapter and the
    budget would silently become one unload per RUN instead of per chapter."""
    with _UNLOAD_BUDGET_LOCK:
        _UNLOAD_BUDGET.clear()


def _claim_unload_budget(base_url: str = None) -> bool:
    key = base_url or tts._resolve()
    with _UNLOAD_BUDGET_LOCK:
        if key in _UNLOAD_BUDGET:
            return False
        _UNLOAD_BUDGET.add(key)
        return True


def _repair_runaway_unit(
    unit: dict, voice_name: str, seed, temperature: float, local_dir: Path,
    output_path_base: str, progress_callback=None, base_url: str = None,
) -> bool:
    """Re-synthesize one runaway line sentence by sentence, then join the
    pieces into the single clip that line was supposed to produce.

    Splitting is the remedy because the failure is a property of the whole
    string, not of any word in it: chapter 8.02-9.01's chunk 157 runs away
    every time as one 259-char line, while its two sentences generate
    perfectly on their own (8.304s + 6.793s = 15.1s, right where a 259-char
    line should land). Retrying the WHOLE line on a different seed was
    measured and ruled out -- four seeds returned byte-identical 35.872s
    runaways.

    A SINGLE-SENTENCE line used to return False here without attempting
    anything at all, because the function was framed as "split and rejoin"
    and a one-sentence line cannot be split. That skipped the per-sentence
    seed retry below, which is the one remedy that has actually been observed
    to work. Measured cost of not trying: book 2's first full render left 3
    of 8,657 chunks failed, and all three were single sentences -- 'Hi Cai,
    Ame.' (12 chars), 'A bit of both.' (14), and one 86-char narrator line.
    Each is a line simply missing from an otherwise finished chapter.

    Trying alternate seeds on a one-sentence line remains UNPROVEN, and the
    whole-line measurement above points against it -- for a single-sentence
    line "the whole line" and "the sentence" are the same string. It is
    attempted anyway because it costs at most three extra calls on a line
    that has already failed, and the alternative is a guaranteed hole in the
    audio.

    What the retry of those three chunks actually showed is more useful than
    the seed question: all three generated CLEANLY on a plain re-run --
    1.76s, 6.47s and 6.55s against caps of 7.32s, 7.54s and 15.46s -- with no
    repair needed. So a runaway on a short line is NOT a property of the
    string, unlike the deterministic chunk-157 case this function was built
    for. Practical consequence: a plain regenerate is the first thing to try
    on a failed short line, and it costs one call. (One of the three, 'A bit
    of both.' at 6.47s, landed within 5% of the 6.79s runaway threshold -- so
    the margin can be thin, and a re-run is not guaranteed to clear it.)

    WHY the re-run differed is not established, but the evidence points at
    qwen3-tts's PER-VOICE CLONE-PROMPT CACHE rather than at sampling. With
    ~1,450 registered voices that cache is evicted and rebuilt constantly,
    and a bad rebuild would give exactly this shape: rare, voice-scoped, and
    cleared by an unload.

    Measured on book 2's 8,638 chunks, which is the useful part:

      * "preceded by a different voice" is NOT evidence -- 85.7% of all
        chunks are, so 3 of 3 failures on a voice switch has p=0.63. Noted
        because it looks compelling and isn't.
      * "first use of that voice in the chapter" IS -- only 17.3% of chunks
        qualify, yet 2 of the 3 failures did (p=0.079). A first use is a
        guaranteed cache miss, hence a rebuild.

    Not established at n=3. Simple accumulation is separately unsupported:
    the failures sat at chapters 7, 15 and 30 of 30, so the gaps GREW rather
    than tightening. If short-line runaways recur, record whether each was a
    first-use of its voice -- that grows n on the one signal that discriminates.

    Convenient consequence: attempt 0 of the seed loop below IS a plain
    re-run on the original seed, which is empirically what cleared all three.
    The alternate seeds are only fallbacks after that.

    Returns True if the line was recovered, False to leave it failed.
    """
    sentences = [s for s in text_chunking.split_into_sentences(unit["text"]) if s.strip()]
    if not sentences:
        return False

    # Ladder: plain retry -> unload + retry -> split. Cheapest first, which is
    # also the order that produces evidence: a runaway cleared by a plain
    # retry says the clone-prompt cache was NOT implicated, one cleared only
    # after an unload says it probably was. See this function's docstring for
    # why that question is still open at n=3.
    for stage in ("retry", "unload"):
        if stage == "unload":
            if not _claim_unload_budget(base_url):
                continue
            if progress_callback:
                progress_callback({"message": f"chunk {unit['index']}: still running away -- unloading the TTS model to drop its "
                                              f"per-voice clone-prompt cache, then retrying once..."})
            try:
                tts.unload(base_url=base_url)
            except tts.TTSError:
                continue
        elif progress_callback:
            progress_callback({"message": f"chunk {unit['index']}: runaway -- retrying the line as-is before splitting..."})
        try:
            result = tts.synthesize(
                text=[unit["text"]], voice=voice_name, output_path=f"{output_path_base}_plain{unit['index']:04d}",
                seed=seed, temperature=temperature, max_new_tokens=_token_cap(unit["text"]), base_url=base_url,
            )
        except tts.TTSError:
            break
        clips = result.get("clips", [])
        piece = local_dir / f"{Path(output_path_base).name}_plain{unit['index']:04d}.wav"
        if clips and not _is_runaway(unit["text"], clips[0].get("duration")):
            piece.replace(local_dir / f"{unit['index']:04d}.wav")
            how = "plain retry" if stage == "retry" else "retry after unloading"
            if progress_callback:
                progress_callback({"message": f"chunk {unit['index']}: recovered by a {how}."})
            _warn(f"runaway recovered by a {how}", unit, server=base_url, seed=seed)
            return True
        piece.unlink(missing_ok=True)

    if progress_callback:
        how = (f"retrying as {len(sentences)} separate sentences" if len(sentences) > 1
               else "single sentence -- retrying on alternate seeds")
        progress_callback({"message": f"chunk {unit['index']}: runaway generation -- {how}..."})

    # One call PER SENTENCE, deliberately not one batched call containing
    # them all. Measured: the two sentences of chunk 157 generate cleanly
    # as separate calls (8.304s and 6.793s) but ran away again when sent
    # together in a single batched call -- whatever the trigger is, it is a
    # property of what shares one call, so the repair has to actually
    # separate them rather than just re-splitting the string.
    # Every piece file this function creates, tracked so a failure part-way
    # through cleans up after itself instead of leaving orphans in the raw
    # directory (found live: an earlier version left its pieces behind on
    # every unsuccessful repair, since cleanup only ran on the success path).
    written = []

    def _cleanup():
        for p in written:
            p.unlink(missing_ok=True)

    pieces = []
    for i, sentence in enumerate(sentences):
        # Seed retry is worth trying HERE even though it was measured
        # useless on the whole line (four seeds, byte-identical 35.872s
        # runaways): at sentence level it demonstrably works -- chunk 157's
        # first sentence runs away on the Narrator's own seed but generates
        # cleanly in 8.304s on a different one. Varying the seed changes
        # sampling only; the voice identity comes from the reference clip,
        # so a line recovered on seed+1 still sounds like the character.
        recovered = None
        for attempt, attempt_seed in enumerate([seed, seed + 1, seed + 2, seed + 3]):
            piece_path = f"{output_path_base}_fix{unit['index']:04d}_{i:03d}"
            try:
                result = tts.synthesize(
                    text=[sentence], voice=voice_name, output_path=piece_path,
                    seed=attempt_seed, temperature=temperature, max_new_tokens=_token_cap(sentence),
                    base_url=base_url,
                )
            except tts.TTSError:
                _cleanup()
                return False
            written.append(local_dir / f"{Path(piece_path).name}.wav")
            clips = result.get("clips", [])
            if not clips:
                _cleanup()
                return False
            if not _is_runaway(sentence, clips[0].get("duration")):
                recovered = local_dir / f"{Path(piece_path).name}.wav"
                break
            if progress_callback and attempt == 0:
                progress_callback({"message": f"chunk {unit['index']}: sentence {i + 1}/{len(sentences)} ran away on its own seed -- trying alternate seeds..."})
        if recovered is None:
            if progress_callback:
                progress_callback({"message": f"chunk {unit['index']}: sentence {i + 1}/{len(sentences)} ran away on every seed tried -- leaving the chunk failed."})
            # A chunk abandoned here leaves a jump-cut in the finished audio
            # and nothing in the file says so: assembly concatenates the
            # chunks that succeeded and moves on. The console line scrolls
            # past during a run hours long, so it is recorded too.
            errlog.record("narration_chunk",
                          f"chunk {unit['index']}: sentence {i + 1}/{len(sentences)} ran away on every seed",
                          label=unit.get("label"), chunk=unit.get("chunk", unit.get("index")),
                          voice=voice_name, seed=seed, sentences=len(sentences), chars=len(sentence))
            _cleanup()
            return False
        pieces.append(recovered)

    if not all(p.is_file() for p in pieces):
        _cleanup()
        return False

    dst = local_dir / f"{unit['index']:04d}.wav"
    concat_list = local_dir / f"_concat_{unit['index']:04d}.txt"
    try:
        concat_list.write_text("".join(f"file '{p.name}'\n" for p in pieces), encoding="utf-8")
        subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy", str(dst)],
            check=True, capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return False
    finally:
        concat_list.unlink(missing_ok=True)
        _cleanup()
    _warn(f"runaway recovered by rendering its {len(sentences)} sentence(s) separately", unit,
          server=base_url, seed=seed)
    return True


def _qwen_entry(unit: dict, status: str, error: str = None) -> dict:
    """Record the reference identity alongside the unchanged legacy chunk hash."""
    return {
        "index": unit["index"],
        "hash": _hash_chunk(unit["text"], unit["voice_name"], unit["seed"], unit["temperature"]),
        "voice_name": unit["voice_name"], "voice_fp": voice_fingerprint(unit["voice_name"]),
        "status": status, "error": error,
    }


def _synthesize_batch_with_backoff(
    batch: list, voice_name: str, seed, temperature: float, local_dir: Path, output_path_base: str,
    max_retries: int = 3, progress_callback=None, base_url: str = None,
) -> list:
    """One batched /v1/voice_clone call for `batch`; on a CUDA-OOM error,
    or a client-side read timeout (confirmed live: under VRAM pressure a
    call can run long enough to blow past tts.TIMEOUT's 900s read timeout
    while the container is still up and healthy -- the same underlying
    symptom as OOM, just caught earlier), split the batch in half and
    retry each half recursively (down to single items) instead of failing
    the whole thing -- see _generate_units_batched's docstring for why
    this exists (batch_size alone can't guarantee safety, since VRAM cost
    depends on a batch's combined text length, not just item count). Any
    other TTSError gets a normal bounded retry at the SAME size first,
    before giving up on that batch.

    Calls tts.synthesize() directly rather than wrapping it in a generic
    retry helper: this function needs to see the real exception to tell OOM
    from any other failure, and a helper that swallows the message and
    returns None cannot support that. tts.py used to carry such wrappers;
    they were removed once this became the only synthesis path.

    Returns entries with index, hash, voice_name, voice_fp, status and error
    for every unit in `batch`, via whatever split resolved it.
    """
    if not batch:
        return []

    # Checked here, not just once per top-level batch in _generate_units_
    # batched's outer loop -- found live: a single batch stuck retrying/
    # splitting internally (the exact scenario this function exists for)
    # can climb several GB while the outer loop's own check never gets
    # another chance to run, since it doesn't see this function's
    # recursion at all. Checking on every attempt/recursive call instead
    # catches VRAM growth that happens DURING a stuck batch, not just
    # between batches.
    current_vram = _qwen_tts_vram_mib() if _vram_is_measured(base_url) else None
    if current_vram is not None and current_vram >= VRAM_UNLOAD_THRESHOLD_MIB:
        if progress_callback:
            progress_callback({"message": f"VRAM at {current_vram:.0f}MiB -- proactively unloading to clear the accumulated voice-prompt cache..."})
        tts.unload(base_url=base_url)

    for attempt in range(max_retries):
        try:
            result = tts.synthesize(
                text=[u["text"] for u in batch], voice=voice_name,
                output_path=output_path_base, seed=seed, temperature=temperature,
                # One cap for the whole call (the server takes a single
                # value per request), so it has to fit the longest line in
                # the batch -- a shorter line's own runaway is still caught
                # by the per-clip _is_runaway check below, which compares
                # against that line's own expected duration.
                max_new_tokens=max(_token_cap(u["text"]) for u in batch),
                base_url=base_url,
            )
            clips = result.get("clips", [])
            base_name = Path(output_path_base).name
            entries = []
            for i, u in enumerate(batch):
                if i >= len(clips):
                    entries.append(_qwen_entry(u, "failed", "response returned fewer clips than requested"))
                    continue
                src_name = f"{base_name}.wav" if len(batch) == 1 else f"{base_name}_{i:04d}.wav"
                src = local_dir / src_name
                dst = local_dir / f"{u['index']:04d}.wav"
                try:
                    src.rename(dst)
                except OSError as e:
                    entries.append(_qwen_entry(u, "failed", f"clip generated but rename failed: {e}"))
                    continue
                # A runaway comes back as a perfectly valid wav of the wrong
                # content (looping speech until the token cap), so nothing
                # upstream would notice it -- without this check it lands in
                # the chapter as "done" and only turns up by listening.
                if _is_runaway(u["text"], clips[i].get("duration")):
                    dst.unlink(missing_ok=True)
                    if _repair_runaway_unit(u, voice_name, seed, temperature, local_dir, output_path_base,
                                            progress_callback, base_url=base_url):
                        entries.append(_qwen_entry(u, "done"))
                    else:
                        # Batch position is recorded because it is the only
                        # discriminating signal we have on WHY short lines run
                        # away, and n is currently 3. Of book 2's three
                        # failures, two were item 1 of their voice's batch --
                        # the moment qwen3-tts builds the clone prompt --
                        # against a 21% base rate. Suggestive, not established;
                        # logging it here grows the sample for free instead of
                        # requiring the analysis to be redone from mtimes.
                        entries.append(_qwen_entry(
                            u, "failed",
                            f"runaway generation ({clips[i].get('duration')}s for {len(u['text'])} chars) "
                            f"and could not be recovered [batch item {i + 1}/{len(batch)}, "
                            f"voice {voice_name.split('/')[-2]}/{voice_name.split('/')[-1]}]",
                        ))
                    continue
                entries.append(_qwen_entry(u, "done"))
            return entries
        except tts.TTSError as e:
            message = str(e)
            restarted = tts.is_restarting(message)
            if restarted:
                # The server exits after an OOM so a clean process replaces it
                # (it used to keep ~13 GB that no unload freed, and every retry
                # failed). Wait for the new one; a server that never comes back
                # is reported as unreachable, so the pool hands the batch on.
                if progress_callback:
                    progress_callback({"message": f"TTS server {base_url or ''} ran out of GPU memory and is restarting -- waiting for it..."})
                _warn("TTS server ran out of GPU memory and restarted", batch=batch, server=base_url)
                if not tts.wait_for_restart(base_url=base_url):
                    raise tts.TTSError(f"Cannot reach the TTS server at {base_url} -- it restarted after running "
                                       f"out of GPU memory and did not come back ({message})")
            if _is_oom_error(message) or _is_timeout_error(message):
                if len(batch) == 1:
                    # Confirmed live: a single item can still OOM even right
                    # after the top-of-function VRAM check passed, because
                    # the _clone_prompts cache can grow past the threshold
                    # DURING this very call. Unconditionally unload (real,
                    # measured evidence just proved the card is over the
                    # edge -- no need to re-check the threshold) and retry,
                    # instead of failing on the very first attempt without
                    # ever using the rest of this loop's max_retries budget.
                    if attempt < max_retries - 1:
                        if progress_callback:
                            progress_callback({"message": f"single item still hit the VRAM limit -- unloading model and retrying (attempt {attempt + 2}/{max_retries})..."})
                        if not restarted:   # a new process holds nothing to unload
                            tts.unload(base_url=base_url)
                        continue
                    reason = "out of GPU memory" if _is_oom_error(message) else "timed out"
                    return [_qwen_entry(batch[0], "failed", f"{reason} even alone, after {max_retries} attempts: {message}")]
                if progress_callback:
                    progress_callback({"message": f"batch of {len(batch)} hit the VRAM limit -- splitting into smaller batches and retrying..."})
                _warn("batch hit the VRAM limit (or timed out) and was split", batch=batch, server=base_url,
                      error=message[:200])
                mid = len(batch) // 2
                left = _synthesize_batch_with_backoff(batch[:mid], voice_name, seed, temperature, local_dir, f"{output_path_base}a",
                                                      max_retries, progress_callback, base_url=base_url)
                right = _synthesize_batch_with_backoff(batch[mid:], voice_name, seed, temperature, local_dir, f"{output_path_base}b",
                                                       max_retries, progress_callback, base_url=base_url)
                return left + right
            if "not downloaded" in message or "Cannot reach" in message or "not registered" in message:
                raise
            if progress_callback:
                progress_callback({"message": f"batch: TTS error on attempt {attempt + 1}/{max_retries}: {message}"})
            _warn(f"TTS error on attempt {attempt + 1}/{max_retries}, retried", batch=batch, server=base_url,
                  error=message[:300])

    errlog.record("narration_chunk", f"{len(batch)} chunk(s) failed: every retry attempt failed",
                  labels=sorted({u.get("label") for u in batch if u.get("label")}), server=base_url)
    return [_qwen_entry(u, "failed", "every retry attempt failed (transient error)") for u in batch]


def _plan_batches(group_units: list, max_items: int, char_budget: int) -> list:
    """Split one voice group into batches costed by *padded* character
    length rather than item count.

    Item count alone is the wrong budget, measured directly (see
    TTS_SETUP.md "Batched narration OOM on a 16GB card"): at a flat
    batch_size=12 the same chapter cost 10.5GB on short lines and 11.3GB+
    on long ones, and real production reached 12.98GB before OOMing -- the
    card can afford twelve short chunks but not twelve long ones, and no
    single flat number is right for both.

    Batched generation pads every sequence in a call to the longest one,
    so a batch's real cost tracks `count * longest_item`, not the sum of
    its texts -- one 300-char chunk batched with eleven 20-char ones costs
    about the same as twelve 300-char chunks, while doing far less useful
    work. Sorting by length before packing keeps similar lengths together,
    which cuts that padding waste and makes the cost estimate honest.

    Ordering is free to change here: every unit carries its own `index`,
    and both the manifest and final assembly read by index rather than by
    generation order (see _generate_units_batched's docstring).
    """
    batches = []
    current, current_max = [], 0
    for unit in sorted(group_units, key=lambda u: len(u["text"])):
        length = len(unit["text"])
        prospective_max = max(current_max, length)
        # A batch always accepts its first item, however long: a single
        # chunk over budget on its own still has to be attempted (the OOM
        # backoff handles it from there), and refusing it would drop it.
        if current and (len(current) + 1 > max_items or (len(current) + 1) * prospective_max > char_budget):
            batches.append(current)
            current, current_max = [unit], length
        else:
            current.append(unit)
            current_max = prospective_max
    if current:
        batches.append(current)
    return batches


def _generate_units_batched(
    units: list, output_dir_prefix: str, batch_size: int, progress_callback=None, cancel_event=None, on_batch_done=None,
    char_budget: int = None, backends: list = None, limits: dict = None,
) -> list:
    """Generate a list of resolve_chapter_units() units via batched /v1/
    voice_clone calls -- groups by (voice_name, seed, temperature) (a batch
    call takes exactly one voice, see tts.synthesize), splits each group
    into chunks of `batch_size`, one API call per chunk. Narrative order doesn't matter here: every unit carries its
    own `index`, and final assembly reads by index, not generation order.

    `output_dir_prefix` is relative to the TTS server's own /output mount
    (ai-tts/output/ on the host) -- a caller passes the real
    "narration/<book>/<label>/raw" prefix for production use, or a
    "_dry_run/..." prefix to keep test output away from real chapter data
    entirely (see dry_run_batch_narration). The SAME directory is also
    reachable locally at _OUTPUT_MOUNT_ROOT/output_dir_prefix (bind-mounted
    -- see module docstring's OUTPUT_ROOT), which is what makes the local
    rename below possible without any container-side call.

    Each batch response lands its clips under the server's own batch-
    suffix naming convention (_resolve_output_path in qwen3-tts's app.py:
    "{base}_{i:04d}.wav" per item when count>1, or bare "{base}.wav" for a
    lone tail item where count==1) -- renamed here, locally, to
    "{unit_index:04d}.wav" in the same directory, so every downstream
    consumer (chapter assembly, resumability's next run) finds each chunk
    at the same indexed path it always has, regardless of which batch
    produced it.

    A batch that hits a CUDA-OOM error specifically gets split in half and
    retried recursively (down to single items if needed) instead of just
    failing outright -- found live: batch_size=12 isn't uniformly safe,
    since a batch's actual VRAM cost depends on its texts' combined length,
    not just item count. A real end-to-end test on a real chapter (298
    chunks) hit real "CUDA out of memory... 13.36 GiB in use" errors on
    ~27% of chunks at a flat batch_size=12 -- the earlier isolated dry run
    happened not to include any long-enough combination to trigger it,
    which is exactly why this needed a real production-scale test to find,
    not just a synthetic one. A non-OOM failure still gets the normal
    bounded retry at the SAME batch size (matching tts.synthesize_with_
    retry's existing convention) before giving up on that batch.

    `on_batch_done(batch_results)`, when given, fires after each top-level
    batch (not each split, not each unit) with that batch's own result
    entries -- lets a caller persist a manifest incrementally at batch
    granularity instead of holding everything until this function returns.
    It is never called concurrently with itself.

    `backends` are TTS server URLs (see tts_pool); None means the primary
    alone. `limits` maps a server URL to its own (max lines, padded-character
    budget) -- the project's TTS Setup; a server not in it uses
    `batch_size`/`char_budget`. With several, each server gets a thread that pulls the next batch
    as soon as it is free (issue #9). They share one output directory, which
    is why every server must mount the same ai-tts/output -- a clip is renamed
    in place by whichever thread received it.

    Returns [{"index", "hash", "status", "error"}, ...], one entry per
    input unit, in `units`' original order -- same manifest-entry shape
    generate_chapter_narration's own per-chunk loop already produces, so a
    caller can merge these directly into its chunks_manifest list.
    """
    local_dir = _mount_root() / output_dir_prefix
    # Breeze units (they carry `instruction`) are not one-voice batches: a
    # Breeze batch mixes voices and directions freely, and only has to share
    # its template and cfg -- plain clone (no negative prompt, cfg 1) or
    # directed clone at the project's direction cfg. Grouped on exactly that.
    breeze = bool(units) and "instruction" in units[0]
    groups = {}
    for unit in units:
        key = (("breeze", bool(unit.get("instruction")), unit.get("cfg")) if breeze
               else (unit["voice_name"], unit["seed"], unit["temperature"]))
        groups.setdefault(key, []).append(unit)

    # Each voice group sorted short to long, as _plan_batches does; a server
    # cuts its next batch off the front when it pulls, at ITS OWN limits (the
    # project's TTS Setup: lines per batch per card). With one server that
    # yields exactly _plan_batches' batches. Numbered at pull time from one
    # counter, so no two batches share an output name in the shared directory.
    default_limits = (batch_size, BATCH_CHAR_BUDGET if char_budget is None else char_budget)
    limits = limits or {}
    pending = deque((key, sorted(group, key=lambda u: len(u["text"]))) for key, group in groups.items())
    numbered = [0]

    def next_batch(base_url):
        """Cut the next batch for `base_url` off the front. Caller holds the lock."""
        max_items, budget = limits.get(base_url, default_limits)
        key, group = pending[0]
        size = len(_plan_batches(group[:max_items], max_items=max_items, char_budget=budget)[0])
        batch, rest = group[:size], group[size:]
        if rest:
            pending[0] = (key, rest)
        else:
            pending.popleft()
        numbered[0] += 1
        return numbered[0], key, batch

    backends = list(backends or [None])
    lock = threading.Lock()
    alive = set(backends)
    results_by_index = {}
    state = {"completed": 0, "cancelled": False, "error": None}
    total = len(units)

    def worker(base_url):
        """Pull batches until none are left. Pull, not a fixed split: the
        cards differ in speed (the R9700 renders new lines at ~80% of the 4070's rate),
        and a static half each would finish when the slower one does."""
        while True:
            with lock:
                if state["error"] is not None or not pending:
                    return
                if cancel_event is not None and cancel_event.is_set():
                    if not state["cancelled"] and progress_callback:
                        progress_callback({"message": "Batched generation cancelled -- not submitting further batches."})
                    state["cancelled"] = True
                    return
                batch_num, key, batch = next_batch(base_url)
            # VRAM check lives inside _synthesize_batch_with_backoff now
            # (runs on every attempt/recursive call, not just once here) --
            # see that function's comment for why checking only at this
            # outer level missed growth happening mid-batch.
            started = time.monotonic()
            try:
                if breeze:
                    import breeze_narration
                    voice_name = "directed" if key[1] else "plain clone"
                    batch_entries = breeze_narration.synthesize_batch(
                        batch, local_dir, f"{output_dir_prefix}/_batch_{batch_num:04d}",
                        progress_callback=progress_callback, base_url=base_url,
                    )
                else:
                    voice_name, seed, temperature = key
                    batch_entries = _synthesize_batch_with_backoff(
                        batch, voice_name, seed, temperature, local_dir, f"{output_dir_prefix}/_batch_{batch_num:04d}",
                        progress_callback=progress_callback, base_url=base_url,
                    )
            except Exception as e:
                with lock:
                    # A server that went away hands its batch back to the others
                    # rather than failing the run -- as long as one is left.
                    # Anything else (an unregistered voice, a missing model) is
                    # wrong for every server alike, and stays fatal.
                    if isinstance(e, tts.TTSError) and _is_unreachable_error(str(e)) and len(alive) > 1:
                        alive.discard(base_url)
                        pending.appendleft((key, batch))   # re-cut by whoever takes it next
                        if progress_callback:
                            progress_callback({"message": f"TTS server {base_url} stopped answering -- "
                                                          f"continuing on {len(alive)} other(s). ({e})"})
                        _warn("a TTS server stopped answering; its batch went to the other server(s)",
                              batch=batch, server=base_url, error=str(e))
                        return
                    if state["error"] is None:
                        state["error"] = e
                return
            elapsed = time.monotonic() - started
            with lock:
                state["completed"] += len(batch)
                for entry in batch_entries:
                    results_by_index[entry["index"]] = entry
                if progress_callback:
                    where = f", on {base_url}" if len(backends) > 1 else ""
                    progress_callback({
                        "message": f"batch {batch_num}: {len(batch)} item(s), {elapsed:.1f}s, voice={voice_name}{where}",
                        "current": state["completed"], "total": total,
                    })
                # Under the lock: callers persist a manifest here, and two
                # servers finishing together must not interleave those writes.
                if on_batch_done:
                    try:
                        on_batch_done(list(batch_entries))
                    except Exception as e:
                        if state["error"] is None:
                            state["error"] = e
                        return

    if len(backends) == 1:
        worker(backends[0])     # in the caller's thread: one server behaves exactly as before
    else:
        threads = [threading.Thread(target=worker, args=(url,), daemon=True) for url in backends]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    if state["error"] is not None:
        raise state["error"]
    if state["cancelled"]:
        return [results_by_index[u["index"]] for u in units if u["index"] in results_by_index]
    return [results_by_index[u["index"]] for u in units]


def dry_run_batch_narration(
    vault_path: Path, book_name: str, label: str, characters: list, *, batch_size: int = 12, progress_callback=None,
) -> dict:
    """Measure real batched-generation throughput/VRAM against a chapter's
    real chunks, without touching the chapter's real manifest/output at
    all -- writes to a "_dry_run/<book>/<label>" prefix under the TTS
    server's own /output mount instead of the real "narration/<book>/
    <label>/raw" one _generate_units_batched would use for production.

    Runs the SAME real units through both an unbatched pass (batch_size=1,
    matching today's actual generate_chapter_narration behavior exactly)
    and a batched pass, back to back, under identical real contention with
    whatever else is using the TTS server at the time (it shares the same
    server-side lock -- see engine.py's TTSEngine._lock) -- a real, not
    idealized, apples-to-apples comparison.

    Returns {"batch_size", "total_units", "unbatched_seconds",
    "batched_seconds", "vram_before_mib", "vram_during_batched_mib",
    "failed_unbatched", "failed_batched"}.
    """
    lines = _read_script(vault_path, book_name, label)
    registered_voices = _registered_voices()
    resolved = resolve_chapter_units(book_name, label, lines, characters, registered_voices)
    units = resolved["units"]
    for unit in units:
        unit["temperature"] = TEMPERATURE_DEFAULT

    if not units:
        return {"batch_size": batch_size, "total_units": 0, "error": "No resolvable units in this chapter."}

    prefix = f"_dry_run/{book_name}/{label}"
    vram_before = _qwen_tts_vram_mib()

    if progress_callback:
        progress_callback({"message": f"Dry run: {len(units)} unit(s) -- unbatched pass (batch_size=1)..."})
    started = time.monotonic()
    unbatched_results = _generate_units_batched(units, f"{prefix}/unbatched", batch_size=1, progress_callback=progress_callback)
    unbatched_seconds = time.monotonic() - started

    if progress_callback:
        progress_callback({"message": f"Dry run: {len(units)} unit(s) -- batched pass (batch_size={batch_size})..."})
    started = time.monotonic()
    batched_results = _generate_units_batched(units, f"{prefix}/batched", batch_size=batch_size, progress_callback=progress_callback)
    vram_during_batched = _qwen_tts_vram_mib()
    batched_seconds = time.monotonic() - started

    return {
        "batch_size": batch_size,
        "total_units": len(units),
        "unbatched_seconds": round(unbatched_seconds, 2),
        "batched_seconds": round(batched_seconds, 2),
        "vram_before_mib": vram_before,
        "vram_during_batched_mib": vram_during_batched,
        "failed_unbatched": [r["index"] for r in unbatched_results if r["status"] == "failed"],
        "failed_batched": [r["index"] for r in batched_results if r["status"] == "failed"],
    }


# Annotations that describe how a chapter is ASSEMBLED rather than what gets
# synthesized. Excluded from the script hash on purpose: that hash gates
# narration reuse, and a paragraph marker changes where a pause goes, not what
# any clip contains. Including it would mark all 61 manifests stale the moment
# the field was added -- disabling chapter_status' fast path book-wide -- to
# record something no chunk's audio depends on.
_NON_AUDIO_FIELDS = ("paragraph_break", "chapter_start")
# Script fields only the Breeze backend renders from. Left out of the Qwen
# hash, so filling directions into an existing script (the "Extend to Breeze"
# pass) does not make every Qwen chapter's manifest shortcut miss.
_BREEZE_ONLY_FIELDS = ("direction",)


def _script_content_hash(lines: list, backend: str = None) -> str:
    skip = _NON_AUDIO_FIELDS
    if audio_backend.resolve(backend) != "breeze":
        skip = skip + _BREEZE_ONLY_FIELDS
    stripped = [{k: v for k, v in line.items() if k not in skip} for line in lines]
    return hashlib.sha256(json.dumps(stripped, sort_keys=True).encode("utf-8")).hexdigest()


# {(vault, book, label): [line indices]} for accepted rewrite entries that
# could not be applied on the last read. Populated by _read_script, which is
# the only place patches are flattened, and read by stale_patch_entries().
# A cache rather than a return value because _read_script has many callers
# and none of them should have to care -- but exactly one of them, the status
# path, must be able to ask.
_STALE_PATCHES: dict = {}


def stale_patch_entries(vault_path: Path, book_name: str, label: str) -> list:
    """Accepted rewrite entries this chapter can no longer apply.

    Non-empty means the chapter is narrating its ORIGINAL text where an
    accepted rewrite was supposed to apply -- usually because it was
    re-chunked, or the chunk window changed, after the pass was accepted.
    Reads the script first so the answer reflects the script as it is now,
    not whenever it was last read.
    """
    try:
        _read_script(vault_path, book_name, label)
    except ChapterNotReadyError:
        return []
    return _STALE_PATCHES.get((str(vault_path), book_name, label), [])


def _read_script(vault_path: Path, book_name: str, label: str, backend: str = None,
                 pristine: bool = False) -> list:
    """Reads and validates one chapter's script JSON. Raises
    ChapterNotReadyError (not FileNotFoundError/KeyError) for either "not
    chunked yet" or "on the pre-emotion schema" -- most non-active-book
    chapters in this vault are still on that older schema (no `emotion`
    key at all), and this must be detected defensively rather than assumed
    away, or generalizing to "every chapter in the book" would crash the
    first time it hits one.

    `pristine` returns the chunker's own lines, no rewrite layer applied --
    for telling what the chunker produced from what a rewrite changed (the
    QC coverage checks). Everything that narrates reads the flattened lines.
    """
    path = _script_path(vault_path, book_name, label)
    if not path.is_file():
        raise ChapterNotReadyError(f"Chapter {label} hasn't been scene-chunked yet.")
    try:
        lines = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        raise ChapterNotReadyError(f"Chapter {label}'s script is unreadable: {e}")
    # Checks whether ANY line has `emotion`, not just lines[0] -- a bare
    # chapter-title line ("Chapter Eleven", no dialogue) never gets an
    # emotion tag by design (see text_chunking._line_sentence_emotions),
    # and can legitimately be lines[0] of a real, fully current chapter.
    # Checking lines[0] alone produced a false "needs_rechunk" on exactly
    # that case, confirmed live on Chapter 10.02-11 (373/374 lines had
    # emotion; only the title line at index 0 didn't) -- a chapter that was
    # actually correct getting permanently misreported as stale.
    if not lines or not any("emotion" in line for line in lines):
        raise ChapterNotReadyError(
            f"Chapter {label}'s script is on an older schema (no per-line emotion) -- re-run scene chunking for it."
        )
    if pristine:
        return lines
    # Accepted rewrite passes (script_enhancement.py) are stored as sparse
    # patches and flattened HERE, deliberately, rather than at the call sites:
    # every consumer -- status, generation, the chunk-hash gate, the doubling
    # check -- must see the same lines. A status path reading pristine text
    # while generation read the rewritten text would report a chapter as
    # fully rendered while its manifest described something else.
    #
    # Two layers: the shared one, then -- for Breeze only -- the Breeze-scoped
    # one (vocal events like "(laughing)", which Qwen would read out loud). The
    # Breeze layer was computed on the text the shared layer produces, so the
    # order is fixed.
    #
    # Then, Breeze only, the vocal-events layer (lib/vocal_events.py), which
    # was computed on the text the two rewrite layers produce.
    breeze = audio_backend.resolve(backend) == "breeze"
    layers = ["both"] + (["breeze"] if breeze else [])
    stale = set()
    for scope in layers:
        patch = script_enhancement.read_patch(vault_path, book_name, "accepted", label, scope)
        if patch:
            lines, layer_stale = script_enhancement.flatten(lines, patch)
            stale.update(layer_stale)
    if breeze:
        events = script_enhancement.read_events_layer(vault_path, book_name, label)
        if events:
            lines, layer_stale = script_enhancement.flatten(lines, events)
            stale.update(layer_stale)
    # flatten() correctly refuses to apply an entry whose line no longer
    # hashes to what it was computed against -- but this is the ONE place
    # every consumer reads a script through, and discarding `stale` here
    # made that refusal invisible. The chapter then narrates the PRISTINE
    # text: it renders without error, reports done, and is only wrong to
    # the ear. Recorded so chapter_status and the QC pass can surface it.
    if stale:
        _STALE_PATCHES[(str(vault_path), book_name, label)] = sorted(stale)
    else:
        _STALE_PATCHES.pop((str(vault_path), book_name, label), None)
    return lines


def speaker_map_for(book_name: str, label: str, lines: list, characters: list, presence: dict = None) -> tuple:
    """({raw script speaker: character name}, {unmatched raw speaker: line
    count}) for one chapter -- the resolution both backends' unit builders
    share (resolve_chapter_units' docstring has the rules)."""
    index = build_alias_index(characters)
    # Phase A's chapters_present alone is not good enough here -- see
    # _presence(). A whole-book loop should build it once and pass it in.
    presence = _presence(book_name, characters) if presence is None else presence
    raw_speakers = {line["speaker"] for line in lines}
    speaker_map = {}
    unmatched = {}
    for raw in raw_speakers:
        if raw == "NARRATOR":
            speaker_map[raw] = character_modeling.NARRATOR_NAME
            continue
        if raw.strip().lower() in FIRST_PERSON_ALIASES:
            # Ambiguous first-person narrator tag (see speaker_matching.
            # FIRST_PERSON_ALIASES -- no single named character can
            # correctly stand in for a shifting first-person POV that
            # changes scene to scene) -- routed to the Narrator as a
            # pragmatic default, by explicit user decision, rather than
            # silently dropped like every other genuinely-ambiguous alias.
            speaker_map[raw] = character_modeling.NARRATOR_NAME
            continue
        canonical = match_speaker(raw, index, label, presence)
        if canonical is None:
            unmatched[raw] = sum(1 for line in lines if line["speaker"] == raw)
        else:
            speaker_map[raw] = canonical

    return speaker_map, unmatched


def clip_cuts(book_name: str, label: str, lines: list, characters: list, presence: dict = None):
    """{line index: [character offsets in its text where a new clip starts
    inside it]} for the narrated `lines` -- where generation cuts a line into
    several clips, for the script view. Built from the same chunk list
    resolve_chapter_units narrates. None when the clips cannot be mapped
    back onto the lines (text_chunking.clip_starts)."""
    folded = text_chunking.fold_silent_lines([{**line, "_i": i} for i, line in enumerate(lines)])
    if audio_backend.active() == "breeze":
        import breeze_narration
        speaker_map, _ = speaker_map_for(book_name, label, lines, characters, presence)
        chunks = [c for _, part in breeze_narration.clip_chunks(lines, speaker_map, min_chunk_chars()) for c in part]
    else:
        chunks = text_chunking.chunk_script_lines(text_chunking.fold_silent_lines(lines), min_chars=min_chunk_chars())
    starts = text_chunking.clip_starts([line["text"] for line in folded], [c[0] for c in chunks])
    if starts is None:
        return None
    cuts = {}
    for position, offset in starts:
        if offset:
            cuts.setdefault(folded[position]["_i"], []).append(offset)
    return cuts


def resolve_chapter_units(book_name: str, label: str, lines: list, characters: list,
                          registered_voices: set, presence: dict = None) -> dict:
    """Turn one chapter's raw script lines into TTS-ready synthesis units.

    Speaker resolution: "NARRATOR" -> character_modeling.NARRATOR_NAME (the
    real, auto-seeded cast member -- not a separate hardcoded voice
    constant like the original script used); everything else ->
    speaker_matching.match_speaker's typo/case-tolerant alias resolution.

    Chunks the FULL, unfiltered line list via text_chunking.chunk_script_
    lines() first, THEN drops unmatched-speaker/blocked chunks -- dropping
    before chunking would let two lines that weren't actually adjacent
    merge into one chunk once the line between them vanished.

    Per chunk, resolves the actual voice name (voice_paths.registry_name,
    book_name/category/character/emotion -- see voice_paths.py) against
    `registered_voices` (one tts.list_voices() call per run, not per
    chunk): exact name if registered, else the EMOTION_VOICE_ALIASES-mapped
    tag's voice if that's registered, else the neutral voice as a
    last-resort fallback -- each fallback is reported via emotion_mapped/
    note, never silent. A character with no neutral voice registered at
    all (seed_vc step never run for them) or no voice_seed assigned
    (neutral voice step never run) is reported as blocked, not attempted
    with a missing voice/seed.

    A character with voice_mode="archetype" (see server.py's classify-cast
    endpoint) is redirected: the registry-name lookup uses their assigned
    generic_cast archetype's name/seed (category=generic_voices) instead of
    their own (category=main_characters), while `character` in the
    returned unit stays the real character name for attribution/manifest
    bookkeeping -- narration should read as that character speaking, even
    though the voice underneath is shared. A raw script speaker label is
    never allowed to resolve directly to an archetype name -- archetypes
    aren't in char_by_name/the alias index at all, only reachable via an
    already-resolved character's own fields.

    Returns {"units": [{"index","text","character","voice_name","seed",
    "temperature","emotion_mapped","note"}, ...],
    "unmatched": {raw_speaker: line_count}, "blocked": {character: reason}}.
    """
    if audio_backend.active() == "breeze":
        import breeze_narration
        return breeze_narration.resolve_units(book_name, label, lines, characters, registered_voices, presence)

    char_by_name = {c["name"]: c for c in characters}
    speaker_map, unmatched = speaker_map_for(book_name, label, lines, characters, presence)

    merged = text_chunking.chunk_script_lines(text_chunking.fold_silent_lines(lines), min_chars=min_chunk_chars())

    blocked = {}
    units = []
    for chunk_text, speaker, emotion, opens_paragraph, opens_chapter in merged:
        if speaker not in speaker_map:
            continue  # unmatched -- already counted above
        character_name = speaker_map[speaker]
        character = char_by_name.get(character_name)
        if character is None:
            blocked[character_name] = "not found in characters.json"
            continue

        if character.get("voice_mode") == "archetype" and character.get("archetype"):
            archetype_name = character["archetype"]
            try:
                archetype = generic_cast.get_archetype(archetype_name)
            except KeyError:
                blocked[character_name] = f"assigned archetype {archetype_name!r} is not a known archetype"
                continue
            category = voice_paths.GENERIC_VOICES
            voice_identity_name = archetype_name
            voice_seed = archetype["voice_seed"]
            not_ready_note = f"assigned archetype {archetype_name!r} has no emotion pack registered yet -- generate the archetype pool first (Voice tab)"
        else:
            category = voice_paths.MAIN_CHARACTERS
            voice_identity_name = character_name
            voice_seed = character.get("voice_seed")
            if voice_seed is None:
                # Recover it from the pack this character already owns. The
                # seed lives next to every generated clip, so characters.json
                # losing it (a vault reset rebuilds that file while the voices,
                # which live outside the vault, survive) is a lost pointer, not
                # a missing voice. Reading it back is the app recovering its own
                # record; blocking a character whose finished pack is sitting
                # right there would send the user to regenerate a voice they
                # already have, under a different identity.
                voice_seed = voice_packs.recorded_seed(book_name, category, voice_identity_name)
            if voice_seed is None:
                blocked[character_name] = ("no voice_seed, and none recorded with any voice pack for this "
                                           "character -- generate their neutral voice (Voice step), or set a "
                                           "seed by hand in that step's seed field")
                continue
            not_ready_note = "no emotion pack registered yet -- run the seed_vc step for this character first"

        neutral_voice = voice_paths.registry_name(book_name, category, voice_identity_name, "neutral")
        if neutral_voice not in registered_voices:
            blocked[character_name] = not_ready_note
            continue

        tag = emotion
        voice_name = voice_paths.registry_name(book_name, category, voice_identity_name, tag)
        emotion_mapped = False
        note = None
        if voice_name not in registered_voices and tag in EMOTION_VOICE_ALIASES:
            tag = EMOTION_VOICE_ALIASES[tag]
            voice_name = voice_paths.registry_name(book_name, category, voice_identity_name, tag)
            emotion_mapped = True
            note = f"emotion {emotion!r} mapped to {tag!r}"
        if voice_name not in registered_voices:
            note = f"emotion {emotion!r} has no registered voice -- fell back to neutral"
            voice_name = neutral_voice
            emotion_mapped = True

        units.append({
            "paragraph_break": opens_paragraph, "chapter_start": opens_chapter,
            "index": len(units), "text": chunk_text, "character": character_name,
            "voice_name": voice_name, "seed": voice_seed,
            "temperature": TEMPERATURE_DEFAULT, "emotion_mapped": emotion_mapped, "note": note,
        })

    return {"units": units, "unmatched": unmatched, "blocked": blocked}


def _registered_voices() -> set:
    """Every voice name the TTS server currently has registered.

    Deliberately lets a connection failure propagate instead of returning
    an empty set. An empty registry and an unreachable server are entirely
    different situations, and collapsing them into "no voices" made a
    stopped container report every character as "no emotion pack
    registered yet -- run the seed_vc step for this character first"
    (confirmed live, after the container was stopped for unrelated
    debugging). That message points at hours of pointless regeneration for
    what is actually `podman-compose up -d qwen3-tts` -- the worst kind of
    wrong, because it's actionable and confident.
    """
    if audio_backend.active() == "breeze":
        import breeze_narration
        return breeze_narration.registered_voices()
    return {v["name"] for v in tts.list_voices()}


def _accepted_path(vault_path: Path, book_name: str) -> Path:
    return _narration_dir(vault_path, book_name) / ".accepted.json"


def read_accepted_map(vault_path: Path, book_name: str) -> dict:
    """{label: script_hash or None} for every chapter marked finished.

    Two on-disk shapes are read. The current one is a mapping, recording WHAT
    each decision was about. The original was a bare list of labels, which
    reads as "finished, but we do not know against which script" -- those are
    grandfathered rather than invalidated, for the same reason legacy chunks
    keep their audio: refusing them would un-finish a book retroactively to
    fix a problem that has not yet bitten it. They gain a hash the next time
    the toggle is used.
    """
    path = _accepted_path(vault_path, book_name)
    if not path.is_file():
        return {}
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if isinstance(stored, list):
        return {label: None for label in stored if isinstance(label, str)}
    if isinstance(stored, dict):
        return {k: v for k, v in stored.items() if isinstance(k, str)}
    return {}


def read_accepted(vault_path: Path, book_name: str) -> set:
    """Labels marked finished, whether or not their script still matches.

    Callers deciding whether to DO something to a chapter should use
    accepted_state() instead -- a chapter whose script has changed since it
    was accepted is not finished any more, it just still carries the flag.
    """
    return set(read_accepted_map(vault_path, book_name))


ACCEPTED_NO = "no"
ACCEPTED_YES = "yes"
ACCEPTED_STALE = "stale"


def accepted_state(vault_path: Path, book_name: str, label: str, lines: list = None) -> str:
    """'no' | 'yes' | 'stale' for one chapter's finished flag.

    'stale' means the flag is set but the chapter's script has changed since
    -- a re-chunk, an accepted rewrite, a different chunk window -- or a voice
    its lines were rendered in has been redesigned since (2026-10-08: the
    flag kept a redesigned character's old voice in two finished chapters,
    Generate all skipping them by design). The chapter now holds different
    content, so the decision no longer describes it.

    This is the last human decision in the codebase with no link back to what
    it was a decision ABOUT; everywhere else now resolves by content
    (script_enhancement guards each edit by base_sha, rendered_clip_paths
    resolves clips by hash, _hash_chunk folds in the voice fingerprint). An
    unguarded flag hides a chapter from generation AND from QC, permanently,
    with no way to notice.
    """
    stored = read_accepted_map(vault_path, book_name)
    if label not in stored:
        return ACCEPTED_NO
    recorded = stored[label]
    if recorded:
        try:
            if lines is None:
                lines = _read_script(vault_path, book_name, label)
        except ChapterNotReadyError:
            return ACCEPTED_YES      # cannot judge; do not silently un-finish
        if _script_content_hash(lines) != recorded:
            return ACCEPTED_STALE
    # Grandfathered flags (accepted before hashes were stored) too: a voice
    # redesigned since is a different chapter whatever the script says.
    return ACCEPTED_STALE if voices_changed(vault_path, book_name, label) else ACCEPTED_YES


def voices_changed(vault_path: Path, book_name: str, label: str) -> list:
    """The voices (character folder names) redesigned since the chapter's
    rendered lines were made in them -- the same rule generation reuses by
    (reusable_prior). [] when nothing changed or nothing is rendered."""
    try:
        manifest = json.loads(_manifest_path(vault_path, book_name, label).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    chunks = manifest.get("chunks", [])
    reusable = reusable_prior(chunks, [{"voice_name": c.get("voice_name")} for c in chunks])
    return sorted({_voice_label(c.get("voice_name", "")) for c in chunks
                   if c.get("status") == "done" and reusable.get(c.get("hash")) is None})


def _voice_label(voice_name: str) -> str:
    """`<book>/<category>/<name>/<clip>` -> `<name>`."""
    parts = voice_name.split("/")
    return parts[-2] if len(parts) >= 2 else voice_name


def set_accepted(vault_path: Path, book_name: str, label: str, accepted: bool) -> set:
    """Mark a chapter as done-as-far-as-it-goes, so "Generate all" stops
    retrying it, and every bulk action skips it.

    Some chunks genuinely cannot be narrated and never will be: this book's
    final chapter carries the author's back matter, five chunks of which are
    bare URLs. Read aloud they are a minute of letter-by-letter noise, they
    hit the runaway cap every time, and no retry or reseed changes that.
    Without a way to say "this is finished", the chapter sits at 285/290
    forever and every whole-book run pays for those five failures again.

    Stores the script hash alongside the label, so the decision stays tied to
    what it was made about. A later re-chunk or accepted rewrite makes the
    entry stale rather than silently applying to different content -- which
    preserves the intent below better than a bare label did: the decision is
    not destroyed by a regeneration, it is re-surfaced when its subject
    changes.

    Deliberately a separate file rather than a manifest field: the manifest
    is derived state, rewritten wholesale on every run, and a human decision
    shouldn't be destroyed by a regeneration.
    """
    current = read_accepted_map(vault_path, book_name)
    if accepted:
        try:
            current[label] = _script_content_hash(_read_script(vault_path, book_name, label))
        except ChapterNotReadyError:
            current[label] = None
    else:
        current.pop(label, None)
    path = _accepted_path(vault_path, book_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(path, json.dumps(current, indent=2, sort_keys=True))
    return set(current)


def rendered_clip_paths(vault_path: Path, book_name: str, label: str, units: list) -> dict:
    """{unit index: Path of its rendered clip} -- resolved by CONTENT HASH
    through the manifest, never by position.

    Clips on disk are named by the index a unit had WHEN IT WAS RENDERED.
    Any change that shifts the unit list (an edited line, a speaker that
    starts or stops resolving, different chunk merging) renumbers every unit
    after it, so `raw/0078.wav` stops being unit 78's audio while remaining a
    perfectly valid clip for some other line. Generation already knows this
    and reuses by hash; anything else reading these clips has to do the same.

    Getting this wrong is not a subtle error. The doubled-clip check compares
    a clip's duration against the text it is supposed to be saying: pair them
    wrongly and a normal 9.4s clip measured against an 18-character line
    reads as 6.4x too long, i.e. "doubled". Measured on this book, index
    lookup produced 90 flagged clips across 24 chapters and every one sampled
    was a mispairing -- the correctly-resolved clips were all normal length.

    Units with no matching entry are simply absent from the result: that
    means "not rendered for this exact text", which is a pending render, not
    a defect.
    """
    manifest_path = _manifest_path(vault_path, book_name, label)
    if not manifest_path.is_file():
        return {}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    by_hash = reusable_prior(manifest.get("chunks", []), units)

    raw_dir = _local_output_dir(book_name, label) / "raw"
    root = raw_dir.resolve()
    paths = {}
    for unit in units:
        source = by_hash.get(_unit_hash(unit))
        if source is None:
            continue
        candidate = (raw_dir / f"{source:04d}.wav").resolve()
        if candidate.is_relative_to(root) and candidate.is_file():
            paths[unit["index"]] = candidate
    return paths


def unmatched_speakers(lines: list, characters: list, alias_index: dict = None,
                       unit: str = None, presence: dict = None, book_name: str = None) -> dict:
    """{raw speaker label: line count} for every label that resolves to no
    character -- the lines narration will SKIP.

    Split out of resolve_chapter_units because it needs none of the
    expensive parts: no TTS registry, no voice resolution, just the alias
    index and some string matching. That matters because chapter_status'
    fast path (a manifest that already covers every unit) deliberately
    skips resolution, and used to report `unmatched: {}` for every finished
    chapter as a result -- so a chapter reading "done / 187 of 187" could be
    silently missing 27 lines of dialogue with nothing anywhere saying so.

    `alias_index` is accepted so a whole-book loop builds it once rather
    than once per chapter.
    """
    if alias_index is None:
        alias_index = build_alias_index(characters)
    counts = {}
    if presence is None:
        presence = _presence(book_name, characters)
    for line in lines:
        raw = line.get("speaker")
        if not raw or raw == character_modeling.NARRATOR_NAME.upper() or raw == "NARRATOR":
            continue
        if raw.lower().strip() in FIRST_PERSON_ALIASES:
            continue  # routed to the Narrator, not skipped
        if match_speaker(raw, alias_index, unit, presence) is None:
            counts[raw] = counts.get(raw, 0) + 1
    return counts


def chapter_status(vault_path: Path, book_name: str, label: str, characters: list,
                   registered_voices: set = None, alias_index: dict = None,
                   presence: dict = None) -> dict:
    """Read-only per-chapter status. Never raises -- a chapter that isn't
    chunked yet or is on the older pre-emotion schema is reported as such,
    not an error.

    `registered_voices` lets a caller doing many chapters fetch the TTS
    registry once and pass it in; omitted, this fetches its own (the
    single-chapter case). Whole-book status was 61 sequential HTTP calls to
    the TTS server for one identical answer, which made the Recording booth
    panel take ~12s to load alone and ~72s each when four clients asked at
    once -- the calls serialize on the TTS container, so concurrent viewers
    multiplied rather than shared the cost.
    """
    base = {"label": label, "total_chunks": 0, "done_chunks": 0, "failed_chunks": [],
            "unmatched": {}, "blocked": {}, "stale_patch": [], "has_audio": _chapter_wav_path(vault_path, book_name, label).is_file(),
            "accepted": False, "accepted_stale": False}
    try:
        lines = _read_script(vault_path, book_name, label)
    except ChapterNotReadyError as e:
        status = "needs_rechunk" if "older schema" in str(e) else "not_chunked"
        return {**base, "status": status}

    manifest_path = _manifest_path(vault_path, book_name, label)
    script_hash = _script_content_hash(lines)
    # Computed BEFORE the manifest shortcut below, not inside the resolve
    # path it skips -- a finished chapter is exactly the case where a
    # silently-dropped speaker is most dangerous, because nothing else on
    # screen suggests anything is missing.
    if presence is None:
        presence = _presence(book_name, characters, vault.book_dir(vault_path, book_name) / "script")
    base["unmatched"] = unmatched_speakers(lines, characters, alias_index, label, presence)
    base["stale_patch"] = _STALE_PATCHES.get((str(vault_path), book_name, label), [])
    state = accepted_state(vault_path, book_name, label, lines)
    base["accepted"] = state == ACCEPTED_YES
    base["accepted_stale"] = state == ACCEPTED_STALE

    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            manifest = None
        # The shortcut is only trustworthy if the manifest actually covers
        # every resolved unit -- a run that got cancelled partway through
        # (or crashed) only ever writes entries for the chunks it reached,
        # so a manifest shorter than total_units must NOT be reported as
        # "done" just because every entry it does have is "done". Confirmed
        # live: cancelling after chunk 3 of 180 left a 3-entry manifest that,
        # without this check, read as a fully "done" 3-chunk chapter.
        if manifest is not None and manifest.get("script_hash") == script_hash:
            chunks = manifest.get("chunks", [])
            total_units = manifest.get("total_units")
            if total_units is not None and len(chunks) == total_units:
                # Done AND still in the voice it was rendered with -- the rule
                # generation reuses by (reusable_prior). Counting every "done"
                # entry reported a chapter whose character was redesigned as
                # finished, while the next run was going to re-render its lines.
                reusable = reusable_prior(chunks, [{"voice_name": c.get("voice_name")} for c in chunks])
                done = [c for c in chunks if c["status"] == "done" and reusable.get(c.get("hash")) is not None]
                changed = sorted({_voice_label(c.get("voice_name", "")) for c in chunks
                                  if c["status"] == "done" and reusable.get(c.get("hash")) is None})
                failed = [c for c in chunks if c["status"] == "failed"]
                status = "done" if chunks and len(done) == len(chunks) else ("partial" if done else "pending")
                return {**base, "status": status, "total_chunks": len(chunks), "done_chunks": len(done),
                        "voice_changed": changed,
                        "failed_chunks": [{"index": c["index"], "error": c.get("error")} for c in failed]}

    # No manifest yet, the script changed since the last one, or the
    # manifest doesn't cover every unit yet (an interrupted prior run) --
    # resolve fresh to report an accurate total/blocked/unmatched summary.
    #
    # This function's contract is "never raises", so the unreachable-server
    # case _registered_voices() now propagates has to be caught here -- but
    # reported as itself, not folded into the blocked/unmatched summary
    # where it would read as missing emotion packs (see _registered_voices).
    try:
        if registered_voices is None:
            registered_voices = _registered_voices()
    except tts.TTSError as e:
        return {**base, "status": "tts_unreachable", "error": str(e)}
    resolved = resolve_chapter_units(book_name, label, lines, characters, registered_voices)
    total = len(resolved["units"])
    done_chunks, failed_chunks = 0, []
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            prior = {c["index"]: c for c in manifest.get("chunks", [])}
            # Counted PER CHUNK, exactly as generate_chapter_narration decides
            # reuse -- deliberately not gated on the whole-file script_hash.
            # That gate made an accepted rewrite report every touched chapter
            # as "0 of N", because one changed line invalidated the count for
            # the whole file. The generator would then reuse ~95% of the audio
            # anyway, so the panel was describing a full re-render that was
            # never going to happen. Status and generation must agree, or the
            # number shown is worse than none.
            raw_dir = _local_output_dir(book_name, label) / "raw"
            # Content-keyed, matching generate_chapter_narration's reuse rule
            # exactly. Counting by index alone would under-report a chapter
            # whose boundaries shifted -- the panel would promise a re-render
            # the generator is not going to perform.
            by_hash = reusable_prior(prior.values(), resolved["units"])
            for unit in resolved["units"]:
                chunk_hash = _unit_hash(unit)
                source = by_hash.get(chunk_hash)
                if source is not None and (raw_dir / f"{source:04d}.wav").is_file():
                    done_chunks += 1
            failed_chunks = [{"index": c["index"], "error": c.get("error")}
                             for c in manifest.get("chunks", []) if c["status"] == "failed"]
        except (json.JSONDecodeError, OSError):
            pass
    if total == 0:
        status = "blocked" if resolved["blocked"] or resolved["unmatched"] else "pending"
    elif done_chunks == 0:
        status = "pending"
    else:
        status = "partial"
    return {**base, "status": status, "total_chunks": total, "done_chunks": done_chunks,
            "failed_chunks": failed_chunks, "unmatched": resolved["unmatched"], "blocked": resolved["blocked"]}


def book_narration_status(text: str, chapters: list, characters: list, vault_path: Path, book_name: str) -> list:
    """Same shape/convention as scene_chunking.phase_4_status -- one entry
    per scene-chunking unit (chapter labels line up 1:1 with
    <book>/script/Chapter <label>.json).
    """
    units = character_modeling.merge_short_chapters(chapters, text=text)

    # One registry fetch for the whole book instead of one per chapter. The
    # answer is identical for every chapter, and chapter_status falls back
    # to fetching its own if this fails, so an unreachable TTS server still
    # gets reported per chapter as "tts_unreachable" rather than blowing up
    # the whole listing.
    try:
        registered_voices = _registered_voices()
    except tts.TTSError:
        registered_voices = None

    alias_index = build_alias_index(characters)
    # Built once for the same reason alias_index is: it globs every script in
    # the book, so per-chapter construction is that cost squared.
    presence = _presence(book_name, characters, vault.book_dir(vault_path, book_name) / "script")
    return [
        chapter_status(vault_path, book_name, unit["label"], characters, registered_voices,
                       alias_index, presence)
        for unit in units
    ]


def _manifest_json(script_hash: str, units: list, chunks: list, assembled_from: list = None) -> str:
    """A chapter manifest. `assembled_from` is the ordered list of clip
    hashes the chapter wav was last built from -- what decides whether it
    must be rebuilt, since "something was synthesized" does not cover a clip
    that only moved or a line that dropped out (issue #55)."""
    payload = {"script_hash": script_hash, "total_units": len(units), "chunks": chunks}
    if assembled_from is not None:
        payload["assembled_from"] = assembled_from
    return json.dumps(payload, indent=2)


def _done_hashes(chunks) -> list:
    return [c["hash"] for c in sorted(chunks, key=lambda c: c["index"]) if c.get("status") == "done"]


def _with_gain(clip_hash: str, gain: float) -> str:
    return f"{clip_hash}@{gain:+g}dB" if gain else clip_hash


def _built_from(chunks, gains: dict = None) -> list:
    """What a chapter wav assembled now would hold: the done clips' hashes,
    each with its voice's gain when it has one (lib/voice_gain.py). Compared
    with the manifest's `assembled_from`, so a changed gain rebuilds the
    chapter -- and with no gains this is exactly _done_hashes, so no chapter
    assembled before gains existed is rebuilt for nothing."""
    gains = voice_gain.load() if gains is None else gains
    return [_with_gain(c["hash"], voice_gain.of_clip(c.get("voice_name"), gains))
            for c in sorted(chunks, key=lambda c: c["index"]) if c.get("status") == "done"]


def _assembled_from(manifest: dict):
    """What the chapter wav was built from. A manifest written before this
    was recorded falls back to its own done clips, which is what the wav was
    assembled from at the time; None when there is no manifest."""
    if not manifest:
        return None
    if "assembled_from" in manifest:
        return manifest["assembled_from"]
    return _done_hashes(manifest.get("chunks", []))


def generate_chapter_narration(
    vault_path: Path, book_name: str, label: str, characters: list, *,
    temperature: float = None, progress_callback=None, cancel_event=None,
) -> dict:
    """Synthesize whatever's missing/changed/failed for one chapter, then
    normalize + concatenate whatever chunks are currently "done" -- even if
    some aren't, unlike the original script, which skipped assembly
    entirely on any single failure. Manifest-driven resumability (see
    resolve_chapter_units's docstring and the module docstring): re-run
    after fixing a missing voice registration and only the previously-
    failed/missing chunks get redone, not the whole chapter.

    Raises ChapterNotReadyError if the chapter hasn't been scene-chunked
    yet or is on the older pre-emotion schema.
    """
    lines = _read_script(vault_path, book_name, label)
    temperature = TEMPERATURE_DEFAULT if temperature is None else temperature

    backends = _prepare_narration(progress_callback)

    registered_voices = _registered_voices()
    resolved = resolve_chapter_units(book_name, label, lines, characters, registered_voices)
    units = resolved["units"]
    for unit in units:
        if "instruction" not in unit:      # Breeze fixes temperature per server
            unit["temperature"] = temperature

    if progress_callback:
        summary_bits = [f"{len(units)} chunk(s) resolved"]
        if resolved["unmatched"]:
            summary_bits.append(f"{len(resolved['unmatched'])} unmatched speaker(s)")
        if resolved["blocked"]:
            summary_bits.append(f"{len(resolved['blocked'])} blocked character(s)")
        progress_callback({"message": f"Chapter {label}: {', '.join(summary_bits)}...", "current": 0, "total": len(units)})

    manifest_path = _manifest_path(vault_path, book_name, label)
    script_hash = _script_content_hash(lines)
    # Deliberately NOT gated on the whole-file script_hash. It used to be, and
    # that threw away the per-chunk hash below for no benefit: any change to
    # any line emptied prior_chunks, so a rewrite pass that touched 17 of 336
    # lines re-synthesized all 289 chunks.
    #
    # _hash_chunk(text, voice_name, seed, temperature) is already a complete
    # guard. A chunk whose text changed gets a different hash and regenerates;
    # a chunk that is byte-identical in text, voice, seed and temperature
    # produces byte-identical audio, so reusing it is correct no matter what
    # else in the file moved. Measured over realistic PG-13-style edits on
    # three real chapters: 92-95% of chunks are reusable and chunk boundaries
    # did not shift at all (260->260, 289->289, 260->260, zero chunks moved),
    # because a word substitution never crosses a merge boundary.
    #
    # This is also why no "dirty" flag is wanted: the hash DERIVES that answer
    # from content, so it cannot go stale the way a stored flag would, and it
    # already covers changes a rewrite-pass flag would miss entirely -- a
    # character demoted to an archetype changes voice_name, and a re-tiered
    # cast changes seed.
    prior_chunks, assembled_before = {}, None
    if manifest_path.is_file():
        try:
            prior = json.loads(manifest_path.read_text(encoding="utf-8"))
            prior_chunks = {c["index"]: c for c in prior.get("chunks", [])}
            assembled_before = _assembled_from(prior)
        except (json.JSONDecodeError, OSError):
            pass

    local_dir = _local_output_dir(book_name, label)
    raw_dir = local_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    narration_dir = _narration_dir(vault_path, book_name)  # manifest + final wav live here, vault-resident
    narration_dir.mkdir(parents=True, exist_ok=True)

    # Resumability pre-pass: classify every unit as already-done (reuse the
    # prior manifest entry untouched) or needs-generating, BEFORE any
    # batching groups units together -- same hash+status+file-exists check
    # this loop always used, just split out so only the needs-generating
    # subset gets passed into the batched call below.
    # Reuse is keyed by CONTENT, falling back to index. A clip is identified
    # by _hash_chunk(text, voice, seed, temperature), so an unchanged chunk
    # that merely MOVED still has its audio on disk -- under the old
    # index-only lookup it was regenerated for no reason.
    #
    # This matters because a rewrite pass shifts boundaries. A length-changing
    # edit ("1/10" -> "one out of ten") can push a line across the merge
    # threshold, renumbering every chunk after it, so one early edit used to
    # invalidate the whole rest of the chapter. Measured on book 2 after
    # accepting a real rewrite: index-keyed reuse salvaged 5,921 of 8,667
    # chunks (68.3%), content-keyed salvages 8,134 (93.9%) -- 2,213 clips,
    # about 2.3 hours of GPU. Worst chapter went from 90/490 to 461/490.
    prior_by_hash = reusable_prior(prior_chunks.values(), units)

    chunks_manifest = []
    todo_units = []
    relocate = []  # (source_index, destination_index) for clips that moved
    for unit in units:
        chunk_hash = _unit_hash(unit)
        raw_path = raw_dir / f"{unit['index']:04d}.wav"
        prior = prior_chunks.get(unit["index"])
        if prior is not None and prior.get("hash") == chunk_hash and prior.get("status") == "done" and raw_path.is_file() \
                and _same_voice(prior):
            chunks_manifest.append(prior)
            continue
        source = prior_by_hash.get(chunk_hash)
        if source is not None and source != unit["index"] and (raw_dir / f"{source:04d}.wav").is_file():
            relocate.append((source, unit["index"]))
            chunks_manifest.append({"index": unit["index"], "hash": chunk_hash, "status": "done", "error": None,
                                    "voice_name": unit["voice_name"], "voice_fp": voice_fingerprint(unit["voice_name"])})
            continue
        todo_units.append({**unit, "label": label, "chunk": unit["index"]})

    # Two-phase so a clip that is both a source and a destination cannot be
    # clobbered mid-shuffle: every source is copied to a temporary name first,
    # and only once all reads are done do the temporaries take their final
    # places.
    if relocate:
        staged = []
        for source, destination in relocate:
            tmp = raw_dir / f"{destination:04d}.wav.reuse"
            tmp.write_bytes((raw_dir / f"{source:04d}.wav").read_bytes())
            staged.append((tmp, raw_dir / f"{destination:04d}.wav"))
        for tmp, final in staged:
            tmp.replace(final)
        if progress_callback:
            progress_callback({"message": f"Chapter {label}: reused {len(relocate)} clip(s) whose chunk moved "
                                          f"(same text, new position) instead of regenerating them."})
    # Written now, not only after a synthesized batch: with nothing left to
    # synthesize the manifest used to keep every index's OLD hash while the
    # files had moved, and each later render shifted the clips again (#55).
    fileio.atomic_write_text(manifest_path, _manifest_json(script_hash, units, chunks_manifest, assembled_before))
    any_new = bool(todo_units)

    def _persist_batch(batch_results):
        # Fires once per batch (not once per chunk) -- coarser than the
        # old per-chunk write, still safe: a mid-chapter crash or Force-
        # stop loses at most one in-flight batch's worth of chunks, not
        # the whole chapter, same durability guarantee at a different
        # granularity.
        chunks_manifest.extend(batch_results)
        fileio.atomic_write_text(manifest_path,
                                 _manifest_json(script_hash, units, chunks_manifest, assembled_before))

    if todo_units:
        _generate_units_batched(
            todo_units, output_dir_prefix=f"narration/{book_name}/{label}/raw", batch_size=BATCH_SIZE,
            progress_callback=progress_callback, cancel_event=cancel_event, on_batch_done=_persist_batch,
            backends=backends, limits=_batch_limits(),
        )

    done_entries = [c for c in chunks_manifest if c["status"] == "done"]
    failed_entries = [c for c in chunks_manifest if c["status"] == "failed"]
    chapter_wav = _chapter_wav_path(vault_path, book_name, label)

    built_from = _built_from(chunks_manifest)
    if (any_new or not chapter_wav.is_file() or built_from != assembled_before) and done_entries:
        _build_chapter_wav(vault_path, book_name, label, units, done_entries, raw_dir, local_dir, chapter_wav,
                           progress_callback)
        fileio.atomic_write_text(manifest_path, _manifest_json(script_hash, units, chunks_manifest, built_from))
        if progress_callback:
            progress_callback({"message": f"Chapter {label}: assembled ({len(done_entries)}/{len(chunks_manifest)} chunk(s))."})

    status = "done" if chunks_manifest and not failed_entries and len(done_entries) == len(units) else "partial"
    return {
        "label": label, "status": status, "total_chunks": len(units), "done_chunks": len(done_entries),
        "failed_chunks": [{"index": c["index"], "error": c["error"]} for c in failed_entries],
        "unmatched": resolved["unmatched"], "blocked": resolved["blocked"],
    }


def _pooled_batch_narration(vault_path: Path, book_name: str, works: list, *,
                            progress_callback=None, cancel_event=None, backends: list = None) -> None:
    """Synthesize the todo units of MANY chapters as one pooled pass.

    Batches take exactly one voice and are capped at BATCH_SIZE, so their
    efficiency depends entirely on how many pending chunks share a voice.
    Generating chapter-by-chapter is fine on a first render, where a chapter
    has hundreds of chunks per voice -- but after a rewrite pass leaves ~6%
    of each chapter dirty, those few chunks scatter across many voices and
    nearly every batch becomes a singleton. Measured on a real re-render:
    143 of 235 batches held ONE item, at 11.72s/chunk against 2.67s for
    batches of 10+, so the run cost 8.70s/chunk versus 3.75s for the
    original full render.

    Pooling across chapters refills those batches from the whole book's
    pending work instead of one chapter's.

    Clips are generated into a single staging directory under temporary
    GLOBAL indices, because `_generate_units_batched` names its output by
    `unit["index"]` in one output directory and two chapters routinely share
    an index. Each finished clip is then moved to its real chapter/index, and
    that chapter's manifest is persisted as its batch lands -- so a cancel or
    crash keeps everything already produced, exactly as the per-chapter path
    does.
    """
    pooled, mapping = [], {}
    for work in works:
        for unit in work["todo_units"]:
            staging_index = len(pooled)
            mapping[staging_index] = (work, unit["index"])
            pooled.append({**unit, "index": staging_index, "chunk": unit.get("chunk", unit["index"])})
    if not pooled:
        return

    voices = len({u["voice_name"] for u in pooled})
    if progress_callback:
        progress_callback({"message": f"Pooling {len(pooled)} pending chunk(s) across {len(works)} chapter(s) "
                                      f"and {voices} voice(s) so batches fill to {BATCH_SIZE}."})

    staging_prefix = f"narration/{book_name}/_pooled/raw"
    staging_dir = _mount_root() / staging_prefix
    staging_dir.mkdir(parents=True, exist_ok=True)

    def _distribute(batch_results):
        touched = {}
        for entry in batch_results:
            work, real_index = mapping[entry["index"]]
            if entry["status"] == "done":
                source = staging_dir / f"{entry['index']:04d}.wav"
                if source.is_file():
                    source.replace(work["raw_dir"] / f"{real_index:04d}.wav")
                else:  # generated but missing on disk -- record as failed rather than claim it
                    entry = {**entry, "status": "failed", "error": "clip missing after generation"}
            work["chunks_manifest"].append({**entry, "index": real_index})
            touched[work["label"]] = work
        for work in touched.values():
            fileio.atomic_write_text(work["manifest_path"], _manifest_json(
                work["script_hash"], work["units"], work["chunks_manifest"], work.get("assembled_from")))

    _generate_units_batched(
        pooled, output_dir_prefix=staging_prefix, batch_size=BATCH_SIZE,
        progress_callback=progress_callback, cancel_event=cancel_event, on_batch_done=_distribute,
        backends=backends, limits=_batch_limits(),
    )


def _prepare_chapter_work(vault_path: Path, book_name: str, label: str, characters: list,
                          registered_voices: set, temperature: float, progress_callback=None) -> dict:
    """Everything generate_chapter_narration does BEFORE synthesis: resolve
    units, reuse what already exists (in place or relocated), and report what
    is left to generate. Pure bookkeeping and file copies -- no TTS call.

    Split out so a batch run can do this for EVERY chapter first and then
    synthesize the union in one pooled pass. See _pooled_batch_narration.
    """
    lines = _read_script(vault_path, book_name, label)
    resolved = resolve_chapter_units(book_name, label, lines, characters, registered_voices)
    units = resolved["units"]
    script_hash = _script_content_hash(lines)
    manifest_path = _manifest_path(vault_path, book_name, label)
    # generate_chapter_narration creates this for the single-chapter path; the
    # pooled batch path goes through here instead and used to skip it, so
    # "Generate all chapters" worked only on a book some earlier run had
    # already created the directory for.
    manifest_path.parent.mkdir(parents=True, exist_ok=True)

    prior_chunks, assembled_before = {}, None
    if manifest_path.is_file():
        try:
            prior = json.loads(manifest_path.read_text(encoding="utf-8"))
            prior_chunks = {c["index"]: c for c in prior.get("chunks", [])}
            assembled_before = _assembled_from(prior)
        except (json.JSONDecodeError, OSError):
            pass
    prior_by_hash = reusable_prior(prior_chunks.values(), units)

    local_dir = _local_output_dir(book_name, label)
    raw_dir = local_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    chunks_manifest, todo_units, relocate = [], [], []
    for unit in units:
        chunk_hash = _unit_hash(unit)
        prior = prior_chunks.get(unit["index"])
        if prior is not None and prior.get("hash") == chunk_hash and prior.get("status") == "done" \
                and (raw_dir / f"{unit['index']:04d}.wav").is_file() and _same_voice(prior):
            chunks_manifest.append(prior)
            continue
        source = prior_by_hash.get(chunk_hash)
        if source is not None and source != unit["index"] and (raw_dir / f"{source:04d}.wav").is_file():
            relocate.append((source, unit["index"]))
            chunks_manifest.append({"index": unit["index"], "hash": chunk_hash, "status": "done", "error": None,
                                    "voice_name": unit["voice_name"], "voice_fp": voice_fingerprint(unit["voice_name"])})
            continue
        todo_units.append({**unit, "hash": chunk_hash, "label": label, "chunk": unit["index"]})

    if relocate:
        staged = []
        for source, destination in relocate:
            tmp = raw_dir / f"{destination:04d}.wav.reuse"
            tmp.write_bytes((raw_dir / f"{source:04d}.wav").read_bytes())
            staged.append((tmp, raw_dir / f"{destination:04d}.wav"))
        for tmp, final in staged:
            tmp.replace(final)
        if progress_callback:
            progress_callback({"message": f"Chapter {label}: reused {len(relocate)} clip(s) whose chunk moved."})
    # Same as generate_chapter_narration: the manifest must follow the moved
    # clips before anything else reads it (#55).
    fileio.atomic_write_text(manifest_path, _manifest_json(script_hash, units, chunks_manifest, assembled_before))

    return {"label": label, "units": units, "script_hash": script_hash, "manifest_path": manifest_path,
            "local_dir": local_dir, "raw_dir": raw_dir, "chunks_manifest": chunks_manifest,
            "todo_units": todo_units, "resolved": resolved, "any_new": bool(todo_units),
            "assembled_from": assembled_before}


def _build_chapter_wav(vault_path: Path, book_name: str, label: str, units: list, done_entries: list,
                       raw_dir: Path, local_dir: Path, chapter_wav: Path, progress_callback=None) -> dict:
    """Normalize a chapter's rendered clips and assemble them with the book's
    pacing into `chapter_wav`. The one assembly both render paths use: a
    chapter rendered from its own Generate button used to be a plain concat,
    with none of the trim and gaps a pooled render or a re-assembly applies
    (issue #58)."""
    if progress_callback:
        progress_callback({"message": f"Chapter {label}: normalizing {len(done_entries)} clip(s)..."})
    ordered = sorted(done_entries, key=lambda c: c["index"])
    gains = voice_gain.load()
    normalized = audio_mastering.normalize_batch([raw_dir / f"{c['index']:04d}.wav" for c in ordered],
                                                 local_dir / "normalized",
                                                 gains=[voice_gain.of_clip(c.get("voice_name"), gains) for c in ordered])
    settings = pacing.load_settings(vault_path, book_name)
    by_index = {u["index"]: u for u in units}
    local_chapter_wav = local_dir / "_full_chapter.wav"
    paced_units = [by_index.get(c["index"], {}) for c in ordered]
    try:
        summary = pacing.assemble(normalized, paced_units, local_chapter_wav, settings)
    except ValueError as e:
        # Pacing trims silence, so a chapter whose every clip is silent has
        # nothing left to pace. That is a broken render, not a reason to fail
        # the job: splice the clips as they are and say so.
        _warn(f"Chapter {label}: {e} Assembled without pacing.", chapter=label)
        settings = {**settings, "enabled": False}
        summary = pacing.assemble(normalized, paced_units, local_chapter_wav, settings)
    if progress_callback and settings.get("enabled"):
        reasons = ", ".join(f"{n} {why}" for why, n in sorted(summary["gap_reasons"].items(), key=lambda kv: -kv[1]))
        progress_callback({"message": f"Chapter {label}: paced -- trimmed {summary['trimmed_seconds']:.0f}s, "
                                      f"inserted {summary['inserted_seconds']:.0f}s ({reasons})."})
    _place_chapter_wav(local_chapter_wav, chapter_wav)
    return summary


def _assemble_chapter(vault_path: Path, book_name: str, work: dict, progress_callback=None) -> dict:
    """Normalize + concatenate a prepared chapter's done clips, write its
    manifest, and report its status. The tail of generate_chapter_narration,
    reused by the pooled path."""
    label, units = work["label"], work["units"]
    chunks_manifest = work["chunks_manifest"]
    fileio.atomic_write_text(work["manifest_path"], _manifest_json(
        work["script_hash"], units, chunks_manifest, work.get("assembled_from")))

    done_entries = [c for c in chunks_manifest if c["status"] == "done"]
    failed_entries = [c for c in chunks_manifest if c["status"] == "failed"]
    chapter_wav = _chapter_wav_path(vault_path, book_name, label)
    built_from = _built_from(chunks_manifest)
    if (work["any_new"] or not chapter_wav.is_file() or built_from != work.get("assembled_from")) and done_entries:
        _build_chapter_wav(vault_path, book_name, label, units, done_entries, work["raw_dir"], work["local_dir"],
                           chapter_wav, progress_callback)
        fileio.atomic_write_text(work["manifest_path"], _manifest_json(
            work["script_hash"], units, chunks_manifest, built_from))
        if progress_callback:
            progress_callback({"message": f"Chapter {label}: assembled ({len(done_entries)}/{len(chunks_manifest)} chunk(s))."})

    status = "done" if chunks_manifest and not failed_entries and len(done_entries) == len(units) else "partial"
    return {"label": label, "status": status, "total_chunks": len(units), "done_chunks": len(done_entries),
            "failed_chunks": [{"index": c["index"], "error": c["error"]} for c in failed_entries],
            "unmatched": work["resolved"]["unmatched"], "blocked": work["resolved"]["blocked"]}


def _record_assembled(vault_path: Path, book_name: str, label: str, hashes: list) -> None:
    """Note in the manifest which clips the chapter wav now holds, leaving
    everything else in it as it was."""
    path = _manifest_path(vault_path, book_name, label)
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    manifest["assembled_from"] = hashes
    fileio.atomic_write_text(path, json.dumps(manifest, indent=2))


def reassemble_chapters(vault_path: Path, book_name: str, characters: list, labels: list, *,
                        skip_finished: bool = True, progress_callback=None, cancel_event=None) -> dict:
    """Re-splice finished chapters from their existing clips.

    Pacing changes how clips are joined, not what they contain, so adopting a
    new setting must not mean re-synthesizing anything. This resolves each
    chapter's units, finds their rendered clips by content hash, and rebuilds
    the chapter wav -- no TTS, no LLM. The manifest's chunks are deliberately
    untouched (nothing about which chunks exist has changed); only its record
    of what the wav was built from is updated.

    Chapters marked finished are skipped by default. The flag means "I have
    listened to this and I am not going back", and silently restyling that
    audio would contradict it as surely as re-rendering would.
    """
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    settings = pacing.load_settings(vault_path, book_name)
    finished = {l for l in labels if accepted_state(vault_path, book_name, l) == ACCEPTED_YES}
    try:
        registered = _registered_voices()
    except tts.TTSError as e:
        return {"error": str(e), "reassembled": [], "skipped": []}

    reassembled, skipped, failed = [], [], []
    for i, label in enumerate(labels, start=1):
        if cancel_event is not None and cancel_event.is_set():
            report("Re-assembly cancelled.")
            break
        if skip_finished and label in finished:
            skipped.append(label)
            continue
        try:
            lines = _read_script(vault_path, book_name, label)
        except ChapterNotReadyError:
            skipped.append(label)
            continue

        units = resolve_chapter_units(book_name, label, lines, characters, registered)["units"]
        clips = rendered_clip_paths(vault_path, book_name, label, units)
        ordered = [u for u in units if u["index"] in clips]
        if not ordered:
            skipped.append(label)
            continue

        report(f"[{i}/{len(labels)}] {label}: re-assembling {len(ordered)} clip(s)...",
               current=i, total=len(labels))
        local_dir = _local_output_dir(book_name, label)
        gains = voice_gain.load()
        clip_gains = [voice_gain.of_clip(u.get("voice_name"), gains) for u in ordered]
        normalized = audio_mastering.normalize_batch([clips[u["index"]] for u in ordered],
                                                     local_dir / "normalized", gains=clip_gains)
        target = local_dir / "_full_chapter.wav"
        try:
            # Off is a butt-splice inside assemble(); it used to be faked here
            # with zero trim margins, which cut every clip to its first and
            # last voiced sample instead (issue #58).
            summary = pacing.assemble(normalized, ordered, target, settings)
        except (ValueError, OSError) as e:
            failed.append({"label": label, "error": str(e)})
            continue

        chapter_wav = _chapter_wav_path(vault_path, book_name, label)
        _place_chapter_wav(target, chapter_wav)
        _record_assembled(vault_path, book_name, label,
                          [_with_gain(_unit_hash(u), g) for u, g in zip(ordered, clip_gains)])
        reassembled.append({"label": label, "seconds": summary["seconds"],
                            "trimmed_seconds": summary["trimmed_seconds"],
                            "inserted_seconds": summary["inserted_seconds"],
                            "gap_reasons": summary["gap_reasons"]})

    total = sum(r["seconds"] for r in reassembled)
    report(f"Re-assembled {len(reassembled)} chapter(s), {total / 3600:.2f}h"
           + (f"; skipped {len(skipped)}" if skipped else "")
           + (f"; {len(failed)} failed" if failed else "") + ".")
    return {"reassembled": reassembled, "skipped": skipped, "failed": failed,
            "settings": settings, "seconds": total}


def _try_pooled_run(vault_path: Path, book_name: str, labels: list, characters: list, *,
                    progress_callback=None, cancel_event=None):
    """Run the whole batch as one pooled synthesis pass, or return None to let
    the caller fall back to the chapter-by-chapter loop.

    Falls back deliberately rather than forcing the new path: pooling only
    pays when the pending work is SPARSE and spread over many voices. On a
    first render each chapter already fills its own batches, and pooling would
    just add a staging copy per clip for nothing. `POOLED_MIN_CHAPTERS` is the
    line -- fewer chapters than that and the per-chapter path is simpler and
    equally fast.
    """
    try:
        registered_voices = _registered_voices()
    except tts.TTSError:
        return None  # unreachable TTS is the per-chapter path's problem to report

    accepted = read_accepted(vault_path, book_name)
    works, done, skipped_not_ready = [], [], []
    for label in labels:
        try:
            work = _prepare_chapter_work(vault_path, book_name, label, characters,
                                         registered_voices, None, progress_callback)
        except ChapterNotReadyError:
            skipped_not_ready.append(label)
            continue
        if not work["todo_units"] and _chapter_wav_path(vault_path, book_name, label).is_file():
            done.append(label)
            continue
        if label in accepted and not work["todo_units"]:
            done.append(label)
            continue
        works.append(work)

    pending = sum(len(w["todo_units"]) for w in works)
    if len(works) < POOLED_MIN_CHAPTERS or not pending:
        return None

    if progress_callback:
        # Said once: the pooled bar counts only this run's chunks.
        progress_callback({"message": f"Narrating {pending} chunk(s) across {len(works)} chapter(s)"
                                      f"{f' ({len(done)} chapter(s) already done)' if done else ''}."})
    backends = _prepare_narration(progress_callback)
    _pooled_batch_narration(vault_path, book_name, works, progress_callback=progress_callback,
                            cancel_event=cancel_event, backends=backends)

    partial, failed_chapters = [], []
    for i, work in enumerate(works, start=1):
        # Per chapter, as the chapter-by-chapter loop does: an ffmpeg failure
        # or pacing's "Every clip was silent" in one chapter used to fail the
        # whole job and leave every later chapter's fresh clips unassembled,
        # without naming the chapter that broke (#62).
        try:
            result = _assemble_chapter(vault_path, book_name, work, progress_callback)
        except Exception as e:
            failed_chapters.append(work["label"])
            errlog.record("narration_assembly", f"Chapter {work['label']}: assembly failed", exc=e,
                          label=work["label"], book=book_name)
            if progress_callback:
                progress_callback({"message": f"Chapter {work['label']}: assembly FAILED -- {e!r}"})
            continue
        (done if result["status"] == "done" else partial).append(work["label"])
        if progress_callback:
            progress_callback({
                "phase": "chapter_complete", "label": work["label"],
                "message": f"Chapter {work['label']}: {result['status']} "
                           f"({result['done_chunks']}/{result['total_chunks']} chunk(s)).",
                "chapter_status": result["status"], "done_chunks": result["done_chunks"],
                "total_chunks": result["total_chunks"], "current": i, "total": len(works),
            })
    return {"done": done, "partial": partial, "skipped_not_ready": skipped_not_ready,
            "failed_chapters": failed_chapters}


def generate_all_chapters_narration(
    text: str, chapters: list, characters: list, vault_path: Path, book_name: str, *,
    only_labels: list = None, progress_callback=None, cancel_event=None,
) -> dict:
    """Loop generate_chapter_narration() over every chapter not already
    fully done. Chapters that aren't chunked yet (or need a re-chunk) are
    skipped and reported, not fatal -- a whole-book run against a partially
    -processed book shouldn't abort on the first not-ready chapter.

    `only_labels` restricts the run to a named set and changes one rule: a
    chapter reporting "done" is NOT skipped. That combination is the whole
    point of it. "done" is decided by chapter_status' manifest fast path,
    which cannot see that a chapter's units no longer match its rendered
    clips -- so a chapter needing 72 chunks re-synthesized still reports
    done, and a whole-book run skips it forever. Naming a chapter explicitly
    is the user overriding that, and it must actually run.

    Chapters marked finished (set_accepted) are skipped either way, including
    when named -- that flag exists precisely to mean "never touch this
    again", and a bulk action honouring it only sometimes would be worse
    than not honouring it at all.
    """
    units = character_modeling.merge_short_chapters(chapters, text=text)
    labels = [unit["label"] for unit in units]
    if only_labels is not None:
        wanted = set(only_labels)
        labels = [l for l in labels if l in wanted]
    # Unconditional, and BEFORE the pooled path sees the list. The pooled
    # path used to render a finished chapter whenever it happened to have
    # pending units (it only skipped one with nothing to do), so the flag
    # held only for chapters that needed no work -- exactly the ones where
    # it did not matter.
    finished = {l for l in labels if accepted_state(vault_path, book_name, l) == ACCEPTED_YES}
    skipped_finished = [l for l in labels if l in finished]
    labels = [l for l in labels if l not in finished]
    if skipped_finished and progress_callback:
        progress_callback({"message": f"Skipping {len(skipped_finished)} chapter(s) marked finished: "
                                      f"{', '.join(skipped_finished)}"})

    pooled_result = _try_pooled_run(vault_path, book_name, labels, characters,
                                    progress_callback=progress_callback, cancel_event=cancel_event)
    if pooled_result is not None:
        return pooled_result

    done, partial, skipped_not_ready, failed_chapters = [], [], [], []
    # Statuses up front, so the job bar can measure only the chapters this
    # run renders: a resumed book used to open at 31/32 and sit there for the
    # whole of the one chapter left. `current` counts already-done chapters
    # too; `skipped` is the baseline the bar measures from (jobs.js).
    statuses = {label: chapter_status(vault_path, book_name, label, characters) for label in labels}
    baseline = sum(1 for label in labels
                   if (statuses[label].get("accepted") and statuses[label]["status"] != "done")
                   or (statuses[label]["status"] == "done" and only_labels is None))
    count = baseline
    if progress_callback and labels:
        progress_callback({"message": f"Narrating {len(labels) - baseline} of {len(labels)} chapter(s)"
                                      f"{f' ({baseline} already done)' if baseline else ''}.",
                           "current": baseline, "total": len(labels), "skipped": baseline})
    for label in labels:
        if cancel_event is not None and cancel_event.is_set():
            if progress_callback:
                progress_callback({"message": "Batch narration cancelled -- not starting further chapters."})
            break
        status = statuses[label]
        if status.get("accepted") and status["status"] != "done":
            # Explicitly accepted as finished despite failures (see
            # set_accepted) -- retrying it every run just re-pays for chunks
            # that provably cannot succeed.
            partial.append(label)
            if progress_callback:
                progress_callback({"message": f"Chapter {label}: accepted as finished ({status['done_chunks']}/{status['total_chunks']}) -- skipping."})
            continue
        if status["status"] == "done" and only_labels is None:
            done.append(label)
            continue
        count += 1
        if status["status"] in ("not_chunked", "needs_rechunk"):
            skipped_not_ready.append(label)
            if progress_callback:
                progress_callback({"message": f"Chapter {label}: {status['status']}, skipping.", "current": count,
                                   "total": len(labels), "unit_done": label})
            continue

        def chapter_progress(event, label=label):
            # The chapter's own chunk counts are its share of the bar, not
            # the job's progress: tag them with the unit they belong to.
            if "total" in event and "phase" not in event:
                event = {**event, "unit": label}
            progress_callback(event)
        try:
            result = generate_chapter_narration(
                vault_path, book_name, label, characters,
                progress_callback=chapter_progress if progress_callback else None, cancel_event=cancel_event,
            )
        except ChapterNotReadyError:
            skipped_not_ready.append(label)
            if progress_callback:
                progress_callback({"current": count, "total": len(labels), "unit_done": label})
            continue
        except Exception as e:
            failed_chapters.append(label)
            if progress_callback:
                progress_callback({"message": f"Chapter {label}: FAILED -- {e!r}",
                                   "current": count, "total": len(labels), "unit_done": label})
            continue
        (done if result["status"] == "done" else partial).append(label)
        if progress_callback:
            # A structured per-chapter completion event, separate from the
            # human-readable messages: a long batch is hours of work, and
            # without this the chapter list only refreshes when the WHOLE run
            # ends, so a finished chapter keeps showing its stale pre-run
            # count. The frontend listens for `phase` and refreshes that one
            # card, rather than parsing prose out of `message`.
            progress_callback({
                "phase": "chapter_complete",
                "label": label,
                "message": f"Chapter {label}: {result['status']} "
                           f"({result['done_chunks']}/{result['total_chunks']} chunk(s)).",
                "chapter_status": result["status"],
                "done_chunks": result["done_chunks"],
                "total_chunks": result["total_chunks"],
                "current": count, "total": len(labels), "unit_done": label,
            })

    return {"done": done, "partial": partial, "skipped_not_ready": skipped_not_ready, "failed_chapters": failed_chapters}
