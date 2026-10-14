"""Breeze TTS 2 narration: the parts of lib/narration.py that differ by backend.

narration.py keeps everything a chapter needs regardless of engine -- reading
the script (with the Breeze-only rewrite and vocal-events layers), manifests,
reuse by content hash, the server pool's pull loop, assembly. It hands over to
this module at four points when the loaded project is switched to Breeze:

  resolve_units       script lines -> synthesis units
  registered_voices   which voices exist (the Breeze tree on disk)
  pool                which Breeze servers to narrate on
  synthesize_batch    one batch on one server, with the retry ladder

HOW A LINE IS DELIVERED. Breeze clones a voice from its anchor and can DIRECT
it with free text. Every unit is directed, at the project's direction cfg (TTS
Setup, default 4, never below breeze_tts.CFG_MIN), by one of:

  its own     the line's `direction` from chunking (or Extend to Breeze). One
              unit per script line -- a direction describes that line's arc,
              so two lines are never merged into one. A line longer than the
              chunker's ~250-300 characters is split at sentence boundaries
              and every piece keeps the line's direction.
  a fallback  for a line with none: a narrator line gets NARRATION_DIRECTION,
              a character's line a sentence built from its emotion tag
              (EMOTION_INSTRUCTIONS). A fallback describes no arc, so
              consecutive lines with the same one merge into ~250-character
              chunks exactly as Qwen merges them, minus the emotion boundary.

Until 2026-10-09 a line with no direction was a PLAIN clone (cfg 1: that
template has no negative prompt), and chunking left most narration undirected
on purpose (77% of Zenith's). By ear that is flat and robotic next to the
directed lines around it -- the user heard the whole narrator that way -- so
nothing is a plain clone any more except the runaway repair's last resort.
Inline vocal events ("(laughs) Yes!") are already in the text the script
layers produce; Breeze performs them, and the narrator never has any.

A unit carries `instruction` and `cfg` on top of Qwen's fields;
narration._unit_hash includes both, so a Breeze unit never matches a Qwen one
and a changed direction cfg or fallback wording re-renders exactly the lines
it reaches. `temperature` is None: Breeze fixes it per server.

The voice is the character's Breeze anchor (Step 3) -- an archetype-mode
character's archetype's -- and the seed its `breeze.seed`. Batches mix voices;
the server samples a batch from one seed (its first item's), the same trade a
Qwen batch makes.
"""
import re
from pathlib import Path

import audio_setup
import breeze_tts
import clip_ending
import character_modeling
import errlog
import generic_cast
import narration
import text_chunking
import tts
import voice_packs
import voice_paths
import workers

# A narrator line with no direction of its own. Delivery only -- never
# identity, which is the anchor's job -- and no music words (Breeze sings
# "melodic", "lilting"...). A first wording, to be settled by ear.
NARRATION_DIRECTION = "Natural, engaged audiobook narration at an easy, steady pace, warm and attentive."

# When a dialogue line has no direction (4% of Zenith's), its emotion tag
# becomes one.
EMOTION_INSTRUCTIONS = {
    "neutral": "Natural and conversational, relaxed and even.",
    "amused": "Amused, with a light smile in the voice.",
    "awe": "Hushed and awed, full of wonder.",
    "contemptuous": "Cold and contemptuous, with open disdain.",
    "despairing": "Despairing and heavy, close to breaking.",
    "fearful": "Fearful and shaky, quick and breathless.",
    "furious": "Furious, sharp and forceful.",
    "joyful": "Joyful and bright, full of energy.",
    "pensive": "Pensive, slow and thoughtful.",
    "sad": "Sad and subdued, quiet and low.",
    "sensual": "Low, warm and intimate.",
    "surprised": "Surprised, with a quick lift in the voice.",
    "tender": "Tender and gentle, soft and warm.",
    "tense": "Tense and clipped, under pressure.",
    "triumphant": "Triumphant and proud, ringing with confidence.",
    "weary": "Weary and tired, slow and flat.",
}

# Runaway cap. Breeze reads plain text at about Qwen's rate (the tag test's
# 50-character control: 2.88 s = 0.058 s/char, against Qwen's 0.0597 p50), so
# narration's affine cap applies -- plus room for each vocal event, which the
# same test measured at up to +6.2 s ("(screams)"; most under +2 s).
EVENT_SECONDS = 6.5
_EVENT = re.compile(r"\([a-z][a-z ]{1,30}\)")

# Server answers that mean "this batch shape failed" rather than "this server
# is broken": the ROCm plain-clone batch bug ("expected scalar type BFloat16
# but found Float", /v1/synthesize_items, 2026-10-02) is one. A batch that
# fails this way is rendered one item at a time, which takes the server's
# streaming path and works -- slower, but nothing is lost while it is open.
_BATCH_SHAPE_ERRORS = ("expected scalar type",)


def direction_cfg() -> float:
    return audio_setup.direction_cfg()


def instruction_for(line: dict, narrator: bool) -> tuple:
    """(what a line is directed with, whether it is the line's own direction
    rather than a fallback)."""
    direction = (line.get("direction") or "").strip()
    if direction:
        return direction, True
    if narrator:
        return NARRATION_DIRECTION, False
    return EMOTION_INSTRUCTIONS.get(line.get("emotion") or "neutral", EMOTION_INSTRUCTIONS["neutral"]), False


def cap_seconds(text: str) -> float:
    events = len(_EVENT.findall(text))
    return narration._cap_seconds(_EVENT.sub("", text)) + EVENT_SECONDS * events


def is_runaway(text: str, seconds, truncated: bool = False) -> bool:
    """Ran into its own cap (narration._is_runaway's rule), or the server
    stopped it. In a batch the server's cap is the LONGEST member's, so a
    short line's runaway shows up as overshooting its own cap, not as
    `truncated`."""
    if truncated:
        return True
    if seconds is None:
        return False
    return seconds >= cap_seconds(text) * narration._RUNAWAY_CAP_FRACTION


# -- voices --------------------------------------------------------------------


def registered_voices() -> set:
    """Every voice Breeze can clone right now: a clip in the Breeze voices tree
    WITH its transcript sidecar (the server refuses one without). Read from
    disk, not asked of a server -- it is the same tree the servers mount, and
    status should not need a server up."""
    root = voice_paths.root()
    if not root.is_dir():
        return set()
    return {str(wav.relative_to(root).with_suffix(""))
            for wav in root.rglob("*.wav")
            if (wav.parent / f"{wav.stem}.reference.txt").is_file()}


def _voice_for(book_name: str, character: dict) -> tuple:
    """(registry name of the anchor, seed, None) -- or (None, None, reason)."""
    name = character["name"]
    if character.get("voice_mode") == "archetype" and character.get("archetype"):
        try:
            archetype = generic_cast.get_archetype(character["archetype"])
        except KeyError:
            return None, None, f"assigned archetype {character['archetype']!r} is not a known archetype"
        voice = voice_paths.registry_name(book_name, voice_paths.GENERIC_VOICES, archetype["name"], "neutral")
        return voice, archetype["breeze"]["seed"], None
    seed = (character.get("breeze") or {}).get("seed")
    if seed is None:
        # Same recovery as Qwen's: the seed is recorded next to the clip.
        seed = voice_packs.recorded_seed(book_name, voice_paths.MAIN_CHARACTERS, name)
    voice = voice_paths.registry_name(book_name, voice_paths.MAIN_CHARACTERS, name, "neutral")
    return voice, seed, None


def _stripped(line: dict) -> dict:
    """A line as the chunker should see it for Breeze: no emotion fields, so
    sentences of one speaker merge without an emotion boundary."""
    out = {"speaker": line["speaker"], "text": line["text"]}
    for key in ("paragraph_break", "chapter_start"):
        if line.get(key):
            out[key] = line[key]
    return out


def clip_chunks(lines: list, speaker_map: dict, min_chars: int) -> list:
    """[(instruction, chunks), ...] in document order: the clips a chapter's
    lines become, as text_chunking.chunk_script_lines tuples, per segment --
    a run of consecutive lines sharing one fallback direction (merged by the
    chunker), or one line with its own direction (split only if too long).
    What resolve_units narrates and the script view marks the cuts of."""
    narrator = character_modeling.NARRATOR_NAME
    segments, run, run_instruction = [], [], None
    for line in text_chunking.fold_silent_lines(lines):
        character_name = speaker_map.get(line["speaker"])
        instruction, own = instruction_for(line, narrator=character_name == narrator)
        if run and (own or instruction != run_instruction):
            segments.append((run, run_instruction))
            run = []
        if own:
            segments.append(([line], instruction))
        else:
            run.append(line)
            run_instruction = instruction
    if run:
        segments.append((run, run_instruction))
    return [(instruction, text_chunking.chunk_script_lines([_stripped(l) for l in seg_lines], min_chars=min_chars))
            for seg_lines, instruction in segments]


def resolve_units(book_name: str, label: str, lines: list, characters: list, registered: set,
                  presence: dict = None) -> dict:
    """narration.resolve_chapter_units for a Breeze project -- same return
    shape, units with `instruction` and `cfg` added (module docstring)."""
    char_by_name = {c["name"]: c for c in characters}
    speaker_map, unmatched = narration.speaker_map_for(book_name, label, lines, characters, presence)
    cfg = direction_cfg()

    blocked, units = {}, []
    voices = {}
    for instruction, chunks in clip_chunks(lines, speaker_map, narration.min_chunk_chars()):
        for chunk_text, speaker, _emotion, opens_paragraph, opens_chapter in chunks:
            if speaker not in speaker_map:
                continue   # unmatched -- counted above
            character_name = speaker_map[speaker]
            character = char_by_name.get(character_name)
            if character is None:
                blocked[character_name] = "not found in characters.json"
                continue
            if character_name not in voices:
                voices[character_name] = _voice_for(book_name, character)
            voice, seed, reason = voices[character_name]
            if reason:
                blocked[character_name] = reason
                continue
            if voice not in registered:
                blocked[character_name] = ("no Breeze voice yet -- design it on the Voice step"
                                           + (" (archetype pool)" if character.get("voice_mode") == "archetype" else ""))
                continue
            if seed is None:
                blocked[character_name] = ("no Breeze seed, and none recorded with its voice -- regenerate its "
                                           "voice on the Voice step, or set a seed by hand there")
                continue
            units.append({
                "paragraph_break": opens_paragraph, "chapter_start": opens_chapter,
                "index": len(units), "text": chunk_text, "character": character_name,
                "voice_name": voice, "seed": seed, "temperature": None,
                "instruction": instruction, "cfg": cfg,
                "emotion_mapped": False, "note": None,
            })
    return {"units": units, "unmatched": unmatched, "blocked": blocked}


# -- servers -------------------------------------------------------------------


def pool(progress_callback=None) -> list:
    """The Breeze servers to narrate on: every enabled one that answers and
    serves THIS project's voices.

    "This project's" is checked by count, as narration.tts_pool does for Qwen:
    podman binds a container's mounts when it is created, so a server created
    before a project switch still serves -- and writes into -- the old one.
    No primary: any one of them may be the only one up."""
    def report(message):
        if progress_callback:
            progress_callback({"message": message})

    root = voice_paths.root()
    expected = sum(1 for _ in root.rglob("*.wav")) if root.is_dir() else 0
    chosen = []
    for url in breeze_tts.servers():
        try:
            # A worker's mirror is a cache filled per request (workers.prepare),
            # not the project: its count says nothing about which project it
            # serves (each request names its own). Counting it skipped every
            # worker card as "bound to a different project". It must answer.
            if workers.for_url(url):
                breeze_tts.health(base_url=url)
                chosen.append(url)
                continue
            serving = len(breeze_tts.list_voices(base_url=url))
        except tts.TTSError as e:
            report(f"Breeze server {url}: not used for this run -- {e}")
            continue
        if serving != expected:
            report(f"Breeze server {url}: serving {serving} voice(s) against this project's {expected} -- it is "
                   f"bound to a different project. Not using it; load the project again to recreate it.")
            continue
        chosen.append(url)
    if not chosen:
        raise breeze_tts.BreezeTTSError(
            "Cannot reach any Breeze TTS server for this project -- open TTS Setup on the Voice step and switch a "
            "card on (its container takes a minute to come up).")
    if len(chosen) > 1:
        report(f"Narrating on {len(chosen)} Breeze servers: {', '.join(chosen)}.")
    return chosen


# -- one batch -----------------------------------------------------------------


def _item(unit: dict, output_path: str, seed=None, instruction="keep") -> dict:
    instruction = unit.get("instruction") if instruction == "keep" else instruction
    item = {"text": unit["text"], "voice": unit["voice_name"], "seed": int(unit["seed"] if seed is None else seed),
            "max_seconds": round(cap_seconds(unit["text"]), 2), "output_path": output_path}
    if instruction:
        item["instruction"] = instruction
        if unit.get("cfg") is not None:
            item["cfg_scale"] = breeze_tts.cfg(unit["cfg"])
    return item


def _entry(unit: dict, status: str, error: str = None) -> dict:
    return {"index": unit["index"], "hash": narration._unit_hash(unit), "status": status, "error": error,
            "voice_name": unit["voice_name"], "voice_fp": narration.voice_fingerprint(unit["voice_name"])}


def _repair(unit: dict, local_dir: Path, output_path_base: str, base_url: str, progress_callback=None) -> bool:
    """A runaway line, alone: its own seed again (a batch's sampling is not a
    single line's), two other seeds, then -- last resort -- the line as a
    plain clone, dropping the direction that may be what it cannot finish
    (issue #54's idea). Each try is a one-item request, which the server runs
    on its streaming path with this line's own cap. True if one came back
    clean, now at `<index>.wav`."""
    tries = [(unit["seed"], "keep"), (unit["seed"] + 1, "keep"), (unit["seed"] + 2, "keep")]
    if unit.get("instruction"):
        tries.append((unit["seed"], None))
    for n, (seed, instruction) in enumerate(tries):
        name = f"{output_path_base}_fix{unit['index']:04d}_{n}"
        try:
            clip = breeze_tts.synthesize_items([_item(unit, name, seed=seed, instruction=instruction)],
                                               base_url=base_url)["clips"][0]
        except tts.TTSError:
            return False
        piece = local_dir / f"{Path(name).name}.wav"
        if not is_runaway(unit["text"], clip.get("seconds"), clip.get("truncated", False)):
            piece.replace(local_dir / f"{unit['index']:04d}.wav")
            how = "as a plain clone (its direction dropped)" if instruction is None else f"alone on seed {seed}"
            if progress_callback:
                progress_callback({"message": f"chunk {unit['index']}: runaway recovered {how}."})
            narration._warn(f"runaway recovered {how}", unit, server=base_url, seed=seed,
                            instruction=unit.get("instruction"))
            return True
        piece.unlink(missing_ok=True)
    errlog.record("narration_chunk", f"chunk {unit.get('chunk', unit['index'])}: Breeze runaway on every try",
                  label=unit.get("label"), chunk=unit.get("chunk", unit["index"]), character=unit.get("character"),
                  voice=unit["voice_name"], seed=unit["seed"], chars=len(unit["text"]),
                  instruction=unit.get("instruction"), server=base_url)
    return False


# Seeds tried, beyond the unit's own, for a clip that ends in a burst (clip_ending).
ENDING_RETRIES = 2


def retry_ending(unit: dict, clip_path: Path, output_path_base: str, base_url: str, progress_callback=None) -> bool:
    """A clip that ends in junk (lib/clip_ending.py): the line alone on
    ENDING_RETRIES other seeds; the first clean one replaces `clip_path`.
    The same seed would give the same burst. False -- the clip left as it
    was, and logged -- when every try still ends in one, cannot finish, or
    the server cannot be asked. Like _repair, the clip keeps the unit's hash:
    its voice and text are unchanged, so nothing downstream re-renders."""
    found = clip_ending.check_file(clip_path)
    for n in range(1, ENDING_RETRIES + 1):
        seed = unit["seed"] + n
        name = f"{output_path_base}_end{unit['index']:04d}_{n}"
        try:
            clip = breeze_tts.synthesize_items([_item(unit, name, seed=seed)], base_url=base_url)["clips"][0]
        except tts.TTSError:
            break
        piece = clip_path.parent / f"{Path(name).name}.wav"
        if clip and not is_runaway(unit["text"], clip.get("seconds"), clip.get("truncated", False)) \
                and not clip_ending.check_file(piece):
            piece.replace(clip_path)
            if progress_callback:
                progress_callback({"message": f"chunk {unit['index']}: noise at the clip's end -- clean on seed {seed}."})
            narration._warn(f"noise at the clip's end, clean on seed {seed}", unit, server=base_url, seed=seed,
                            burst=found)
            return True
        piece.unlink(missing_ok=True)
    narration._warn(f"noise at the clip's end on {ENDING_RETRIES + 1} seeds -- kept as it was", unit,
                    server=base_url, burst=found)
    return False


def repair_clip_endings(vault_path: Path, book_name: str, characters: list, labels: list, *,
                        skip_finished: bool = True, progress_callback=None, cancel_event=None) -> dict:
    """For chapters already rendered: every clip that ends in junk
    (lib/clip_ending.py) gets retry_ending, and each chapter with a fixed
    clip is re-assembled. Clips are found by content hash, as re-assembly
    finds them; chapters marked finished are left alone unless asked."""
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    import resource_monitor
    resource_monitor.wait_until_llm_unloaded(progress_callback=progress_callback)
    servers = pool(progress_callback)
    registered = narration._registered_voices()
    finished = {l for l in labels if narration.accepted_state(vault_path, book_name, l) == narration.ACCEPTED_YES}
    found = fixed = 0
    kept, rebuilt, cancelled = [], [], False
    for i, label in enumerate(labels, start=1):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        if skip_finished and label in finished:
            continue
        try:
            lines = narration._read_script(vault_path, book_name, label)
        except narration.ChapterNotReadyError:
            continue
        units = narration.resolve_chapter_units(book_name, label, lines, characters, registered)["units"]
        clips = narration.rendered_clip_paths(vault_path, book_name, label, units)
        flagged = [u for u in units if u["index"] in clips and clip_ending.check_file(clips[u["index"]])]
        report(f"[{i}/{len(labels)}] {label}: {len(flagged)} clip(s) end in noise", current=i, total=len(labels))
        changed = 0
        for n, unit in enumerate(flagged):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            found += 1
            if retry_ending({**unit, "label": label}, clips[unit["index"]],
                            f"narration/{book_name}/{label}/raw/_ending", servers[n % len(servers)], progress_callback):
                fixed += 1
                changed += 1
            else:
                kept.append({"label": label, "index": unit["index"], "text": unit["text"][:120]})
        if changed:
            narration.reassemble_chapters(vault_path, book_name, characters, [label], skip_finished=False)
            rebuilt.append(label)
        if cancelled:
            break
    report(f"Clip endings: {fixed} of {found} fixed on another seed, {len(kept)} still noisy; "
           f"{len(rebuilt)} chapter(s) rebuilt" + (" (cancelled)" if cancelled else "") + ".")
    return {"found": found, "fixed": fixed, "kept": kept, "rebuilt": rebuilt, "cancelled": cancelled}


def synthesize_batch(batch: list, local_dir: Path, output_path_base: str, *, max_retries: int = 3,
                     progress_callback=None, base_url: str = None) -> list:
    """One /v1/synthesize_items request for `batch` on `base_url`; every clip
    renamed to `<unit index>.wav` in `local_dir`. narration.
    _synthesize_batch_with_backoff's contract and ladder, for Breeze:

      * out of memory or a read timeout: split in half and recurse, down to
        single items; a server that announces its restart is waited for;
      * the ROCm batch-shape bug: one item at a time (_BATCH_SHAPE_ERRORS);
      * "Cannot reach": raised, so the pool hands the batch to another server;
      * a runaway clip: _repair;
      * anything else: retried at the same size, then the batch is failed.

    Returns one manifest entry per unit."""
    if not batch:
        return []
    items = [_item(u, f"{output_path_base}_{i:04d}") for i, u in enumerate(batch)]
    base_name = Path(output_path_base).name
    for attempt in range(max_retries):
        try:
            clips = breeze_tts.synthesize_items(items, base_url=base_url).get("clips", [])
        except tts.TTSError as e:
            message = str(e)
            restarted = tts.is_restarting(message)
            if restarted:
                if progress_callback:
                    progress_callback({"message": f"Breeze server {base_url} ran out of GPU memory and is restarting -- waiting for it..."})
                narration._warn("Breeze server ran out of GPU memory and restarted", batch=batch, server=base_url)
                if not breeze_tts.wait_for_restart(base_url):
                    raise breeze_tts.BreezeTTSError(f"Cannot reach the Breeze server at {base_url} -- it restarted "
                                                    f"after running out of GPU memory and did not come back ({message})")
            if len(batch) > 1 and any(marker in message for marker in _BATCH_SHAPE_ERRORS):
                if progress_callback:
                    progress_callback({"message": f"batch of {len(batch)} failed as a batch on {base_url} ({message[:120]}) "
                                                  f"-- rendering its lines one at a time."})
                narration._warn("batch failed as a batch and was rendered one line at a time", batch=batch,
                                server=base_url, error=message[:200])
                out = []
                for i, unit in enumerate(batch):
                    out += synthesize_batch([unit], local_dir, f"{output_path_base}s{i:03d}", max_retries=max_retries,
                                            progress_callback=progress_callback, base_url=base_url)
                return out
            if narration._is_oom_error(message) or "timed out waiting" in message:
                if len(batch) == 1:
                    if attempt < max_retries - 1:
                        continue
                    reason = "out of GPU memory" if narration._is_oom_error(message) else "timed out"
                    errlog.record("narration_chunk", f"{reason} even alone, after {max_retries} attempts",
                                  label=batch[0].get("label"), chunk=batch[0].get("chunk"), server=base_url,
                                  error=message[:300])
                    return [_entry(batch[0], "failed", f"{reason} even alone, after {max_retries} attempts: {message}")]
                if progress_callback:
                    progress_callback({"message": f"batch of {len(batch)} hit the VRAM limit on {base_url} -- splitting..."})
                narration._warn("batch hit the VRAM limit (or timed out) and was split", batch=batch,
                                server=base_url, error=message[:200])
                mid = len(batch) // 2
                return (synthesize_batch(batch[:mid], local_dir, f"{output_path_base}a", max_retries=max_retries,
                                         progress_callback=progress_callback, base_url=base_url)
                        + synthesize_batch(batch[mid:], local_dir, f"{output_path_base}b", max_retries=max_retries,
                                           progress_callback=progress_callback, base_url=base_url))
            if narration._is_unreachable_error(message) or "no clip for voice" in message \
                    or "no transcript sidecar" in message:
                raise
            if progress_callback:
                progress_callback({"message": f"batch: Breeze error on attempt {attempt + 1}/{max_retries}: {message}"})
            narration._warn(f"Breeze error on attempt {attempt + 1}/{max_retries}, retried", batch=batch,
                            server=base_url, error=message[:300])
            continue

        entries = []
        for i, unit in enumerate(batch):
            if i >= len(clips) or clips[i] is None:
                entries.append(_entry(unit, "failed", "response returned fewer clips than requested"))
                continue
            src = local_dir / f"{base_name}_{i:04d}.wav"
            dst = local_dir / f"{unit['index']:04d}.wav"
            try:
                src.rename(dst)
            except OSError as e:
                entries.append(_entry(unit, "failed", f"clip generated but rename failed: {e}"))
                continue
            clip = clips[i]
            if is_runaway(unit["text"], clip.get("seconds"), clip.get("truncated", False)):
                dst.unlink(missing_ok=True)
                if progress_callback:
                    progress_callback({"message": f"chunk {unit['index']}: runaway ({clip.get('seconds')}s for "
                                                  f"{len(unit['text'])} chars) -- retrying it alone..."})
                if _repair(unit, local_dir, output_path_base, base_url, progress_callback):
                    entries.append(_entry(unit, "done"))
                else:
                    entries.append(_entry(unit, "failed",
                                          f"runaway generation ({clip.get('seconds')}s for {len(unit['text'])} chars) "
                                          f"on every seed and as a plain clone"))
                continue
            if clip_ending.check_file(dst):
                if progress_callback:
                    progress_callback({"message": f"chunk {unit['index']}: noise at the clip's end -- retrying it alone..."})
                retry_ending(unit, dst, output_path_base, base_url, progress_callback)
            entries.append(_entry(unit, "done"))
        return entries

    errlog.record("narration_chunk", f"{len(batch)} chunk(s) failed: every retry attempt failed",
                  labels=sorted({u.get("label") for u in batch if u.get("label")}), server=base_url)
    return [_entry(u, "failed", "every retry attempt failed (transient error)") for u in batch]
