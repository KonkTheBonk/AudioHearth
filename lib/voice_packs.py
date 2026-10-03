"""Voice packs as portable objects, instead of folders addressed by name.

A pack is everything one identity narrates with: the neutral anchor plus its
15 seed-vc emotion conversions, in one folder under voice_paths.VOICES_ROOT.
It is expensive -- one TTS design call and 15 conversions -- and until now it
was reachable ONLY by exact folder name, because voice_paths derives both the
path and the TTS registry name from <book>/<category>/<character name>.

Two costs of that, both found live:

  * A rename orphans a finished pack. "Jack Sanguis" became "Jax Sanguis"
    between generations; its complete 16-clip pack (seed 1009) stayed on disk
    while the panel reported "no clip" for Jax, with no way to reattach it
    that did not involve renaming a folder by hand.
  * Nothing crosses projects. A second book in a series regenerates the whole
    generic pool and every shared identity from scratch.

This module makes a pack self-describing (`pack.json`) and adoptable
(`import_pack`). It deliberately does NOT decide which pack belongs to which
character -- that matcher is a later piece, and this exists partly to give it
something to match ON.
"""
import json
import shutil
import time
from pathlib import Path

import audio_backend
import emotion_conversion
import fileio
import seed_registry
import tts
import validation
import voice_paths

MANIFEST = "pack.json"

# emotion_references packs hold the shared conversion SOURCES, which have no
# neutral -- nothing converts onto it (emotion_conversion.POOL_EMOTIONS).
# Everything else carries the full set including the anchor.
#
# A Breeze pack is the anchor alone: delivery is directed per line, so there is
# no emotion set and no conversion sources. `backend` defaults to the loaded
# project's -- the tree voice_paths.root() reads.
def expected_clips(category: str, backend: str = None) -> list:
    if audio_backend.resolve(backend) != audio_backend.DEFAULT:
        return [] if category == voice_paths.EMOTION_REFERENCES else ["neutral"]
    return (emotion_conversion.POOL_EMOTIONS if category == voice_paths.EMOTION_REFERENCES
            else emotion_conversion.EMOTIONS)


def manifest_path(folder: Path) -> Path:
    return Path(folder) / MANIFEST


def read_manifest(folder: Path, book: str = None, category: str = None, name: str = None) -> dict:
    """The pack's manifest, SYNTHESIZED from neutral.meta.json when the file
    is absent.

    The fallback is not a nicety. Every pack that existed when this module was
    written predates the manifest -- including the one the feature was built to
    rescue -- so a reader that only understood pack.json would report the whole
    existing library as undescribed. Everything the manifest carries was
    already being persisted inside the neutral clip's own sidecar; this only
    promotes it to pack level, so recovering it is a re-read, not a guess.

    Returns {} for a folder that is not a pack at all.
    """
    folder = Path(folder)
    path = manifest_path(folder)
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass  # fall through and rebuild it from what is on disk
    meta = folder / "neutral.meta.json"
    if not meta.is_file():
        # emotion_references and a pack whose anchor was discarded have no
        # neutral sidecar. Still a pack, just an undescribed one.
        if not any(folder.glob("*.wav")):
            return {}
        return {"character": name or folder.name, "book": book, "category": category,
                "voice_seed": None, "instruct": None, "instruct_inputs": None,
                "aliases": [], "archetype": None, "source": "unknown",
                "imported_from": None, "created_at": None}
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        data = {}
    return {
        "character": name or folder.name,
        "aliases": [],
        "book": book,
        "category": category,
        "voice_seed": data.get("seed"),
        "instruct": data.get("instruct"),
        "instruct_inputs": data.get("instruct_inputs"),
        "archetype": None,
        "source": data.get("source") or "generated",
        "imported_from": None,
        "created_at": data.get("generated_at"),
    }


def write_manifest(book_name: str, category: str, name: str, character: dict = None, *,
                   source: str = "generated", imported_from: dict = None) -> dict:
    """Record what this pack IS, next to the clips themselves.

    `instruct_inputs` is the part that matters later: it is the resolved voice
    description (sex, age bucket and number, pitch, characteristics, human or
    not) that voice_enrichment produced, and it is what a cross-project matcher
    will score on. Written on every generation, cheaply and idempotently,
    rather than backfilled on demand -- a description that only appears for
    packs made after the matcher exists is a description the matcher cannot use
    on the library it was built for.
    """
    folder = voice_paths.folder(book_name, category, name)
    folder.mkdir(parents=True, exist_ok=True)
    existing = read_manifest(folder, book_name, category, name)
    character = character or {}
    manifest = {
        "character": name,
        "aliases": list(character.get("aliases") or existing.get("aliases") or []),
        "book": book_name,
        "category": category,
        "voice_seed": character.get("voice_seed", existing.get("voice_seed")),
        "instruct": existing.get("instruct"),
        "instruct_inputs": existing.get("instruct_inputs"),
        "archetype": character.get("archetype") or existing.get("archetype"),
        "source": source,
        "imported_from": imported_from,
        "created_at": existing.get("created_at") or time.strftime("%Y-%m-%dT%H:%M:%S"),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    # The neutral sidecar is written after this in some call orders, so prefer
    # its values when they are already there and richer than the character's.
    meta = folder / "neutral.meta.json"
    if meta.is_file():
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
            manifest["instruct"] = data.get("instruct", manifest["instruct"])
            manifest["instruct_inputs"] = data.get("instruct_inputs", manifest["instruct_inputs"])
            if data.get("seed") is not None:
                manifest["voice_seed"] = data["seed"]
        except (json.JSONDecodeError, OSError):
            pass
    fileio.atomic_write_text(manifest_path(folder), json.dumps(manifest, indent=2, ensure_ascii=False))
    return manifest


def describe(folder: Path, book: str, category: str, name: str) -> dict:
    """One pack, in the shape the picker renders."""
    folder = Path(folder)
    wanted = expected_clips(category)
    available = [e for e in wanted if (folder / f"{e}.wav").is_file()]
    manifest = read_manifest(folder, book, category, name)
    if not manifest and not available:
        return {}
    neutral_meta = folder / "neutral.meta.json"
    neutral_text = None
    if neutral_meta.is_file():
        try:
            neutral_text = json.loads(neutral_meta.read_text(encoding="utf-8")).get("text")
        except (json.JSONDecodeError, OSError):
            neutral_text = None
    return {
        "root": str(voice_paths.root()),
        "book": book, "category": category, "name": name,
        "clips": len(available), "total": len(wanted),
        "complete": len(available) == len(wanted),
        "seed": manifest.get("voice_seed"),
        "instruct": manifest.get("instruct"),
        "neutral_text": neutral_text,
        "has_manifest": manifest_path(folder).is_file(),
        "manifest": manifest,
    }


def packs_in(root: Path, book: str, category: str = None) -> list:
    """Every pack under one book folder. A partial pack is returned and
    labelled by its clip count, not hidden -- "9/16" is information a human
    can act on, and hiding it would silently drop a pack mid-generation."""
    root = Path(root)
    categories = ([category] if category else
                  [voice_paths.MAIN_CHARACTERS, voice_paths.GENERIC_VOICES, voice_paths.EMOTION_REFERENCES])
    out = []
    for cat in categories:
        base = root / book / cat
        if not base.is_dir():
            continue
        for folder in sorted(p for p in base.iterdir() if p.is_dir()):
            entry = describe(folder, book, cat, folder.name)
            if entry:
                entry["root"] = str(root)
                out.append(entry)
    return out


def scan(root: Path = None) -> list:
    """Every pack under every book in `root`."""
    root = Path(root) if root else voice_paths.root()
    if not root.is_dir():
        return []
    out = []
    for book_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        out.extend(packs_in(root, book_dir.name))
    return out


def unused_in(book_name: str, characters: list, root: Path = None) -> list:
    """Packs in THIS book's main_characters folder that no current cast member
    owns -- what the picker offers first.

    Compared on validation.normalized_name, an exact comparison modulo case and
    punctuation. Deliberately NOT fuzzy: the whole point is to surface the pack
    left behind by a rename, and "Jack Sanguis" is one edit from "Jax Sanguis".
    A fuzzy comparison would judge them the same character and hide the only
    pack anyone wants to import.
    """
    root = Path(root) if root else voice_paths.root()
    owned = {validation.normalized_name(c.get("name")) for c in characters if c.get("name")}
    return [p for p in packs_in(root, book_name, voice_paths.MAIN_CHARACTERS)
            if validation.normalized_name(p["name"]) not in owned]


def recorded_seed(book_name: str, category: str, name: str) -> int:
    """The voice seed this identity's pack on disk was built with, or None.

    Recovery, not invention. The seed is written next to every generated clip
    (neutral.meta.json's "seed") and mirrored into pack.json -- so when
    characters.json has lost it, the app is reading back its own record rather
    than assigning something new.

    That loss is a real state, not a hypothetical: resetting a book's vault
    data rebuilds characters.json while the voices, which live outside the
    vault, survive untouched. Measured on the test book, 7 of 9 main-cast
    characters had a finished pack whose seed characters.json no longer knew,
    which blocked narration for all seven and would have made "Regenerate" draw
    a NEW identity for each of them instead of reproducing their own.
    """
    folder = voice_paths.folder(book_name, category, name)
    if not folder.is_dir():
        return None
    seed = read_manifest(folder, book_name, category, name).get("voice_seed")
    return seed if isinstance(seed, int) else None


def _reference_texts() -> dict:
    return json.loads(emotion_conversion.REFERENCE_TEXTS_PATH.read_text(encoding="utf-8"))


def _neutral_transcript(folder: Path) -> str:
    """The exact words spoken in the neutral clip. Cloning conditions on it, so
    an approximate one degrades every voice built from this pack."""
    ref = Path(folder) / "neutral.reference.txt"
    if ref.is_file():
        text = ref.read_text(encoding="utf-8").strip()
        if text:
            return text
    meta = Path(folder) / "neutral.meta.json"
    if meta.is_file():
        try:
            return (json.loads(meta.read_text(encoding="utf-8")).get("text") or "").strip()
        except (json.JSONDecodeError, OSError):
            pass
    return ""


def import_pack(src_root: Path, src_book: str, src_category: str, src_name: str,
                dst_book: str, dst_category: str, dst_name: str, *,
                character: dict = None, progress_callback=None) -> dict:
    """Adopt an existing pack under a new identity: copy the clips, then
    RE-REGISTER every one of them under the destination's registry names.

    The re-registration is the whole job, not a finishing touch. A registry
    name embeds <book>/<category>/<character>, so a copied clip is inert until
    the TTS server is told about it under the name narration will ask for.

    What must not happen here is copying the .reference.txt sidecars across.
    emotion_conversion._already_registered decides a pack is registered by
    their presence -- so copying them would make every downstream check report
    a complete, registered pack while the server had no such voice, and every
    line would fail to narrate with nothing anywhere reporting why. They are
    written by the TTS server as a side effect of register_voice, so letting
    registration produce them keeps that check honest: if this function dies
    half way, the pack correctly reads as unregistered and the existing repair
    tier in generate_emotion_pack can finish it.

    neutral.reference.txt is the one exception, copied deliberately: that same
    repair tier reads it to recover the anchor's transcript, and without it a
    later repair would re-register the neutral clip with an empty one.
    """
    src = Path(src_root) / src_book / src_category / src_name
    if not src.is_dir():
        raise FileNotFoundError(f"No voice pack at {src}")
    wanted = expected_clips(dst_category)
    available = [e for e in wanted if (src / f"{e}.wav").is_file()]
    if not available:
        raise FileNotFoundError(f"{src} holds no clips for category {dst_category!r}")
    # Checked before anything is touched: Breeze clones from the clip AND its
    # transcript, so a pack without one would replace a working voice with a
    # broken one.
    if audio_backend.active() != audio_backend.DEFAULT and not _neutral_transcript(src):
        raise FileNotFoundError(f"{src} has no transcript for its neutral clip (neutral.reference.txt) -- "
                                f"Breeze cannot clone a voice without one.")

    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    dst = voice_paths.folder(dst_book, dst_category, dst_name)
    if src.resolve() == dst.resolve():
        raise ValueError("That is the same voice -- nothing to import.")
    # Clear whatever is there first, registrations included, so an import over
    # a half-finished pack cannot leave one emotion from the previous identity
    # behind -- a single stale clip is one line in the wrong voice, which is
    # exactly the kind of error that only shows up in the finished audio.
    # Breeze has no server registry: a clip and its transcript sidecar in the
    # tree ARE the registration, and the copy below writes both.
    breeze = audio_backend.active() != audio_backend.DEFAULT
    registered_voices = ({v["name"] for v in tts.list_voices()} if not breeze and tts.is_available()
                         else set())
    if dst.is_dir():
        emotion_conversion.discard_emotion_pack(dst_book, dst_category, dst_name,
                                                registered_voices=registered_voices)
        import voice_generation  # local: voice_generation imports this module
        voice_generation.discard_neutral_voice(dst_book, dst_category, dst_name,
                                               registered_voices=registered_voices)
        # Then sweep whatever those two did not know about. They clear the
        # emotion set and the anchor, which is right for their own job, but a
        # folder is ONE identity -- a clip left behind under some other name is
        # one line in the wrong voice, and that only ever shows up in the
        # finished audio.
        for pattern in ("*.wav", "*.meta.json", "*.reference.txt"):
            for leftover in dst.glob(pattern):
                leftover.unlink()
    dst.mkdir(parents=True, exist_ok=True)

    transcript = _neutral_transcript(src)
    report(f"Copying {len(available)} clip(s) from {src_book}/{src_name}...")
    for emotion in available:
        shutil.copyfile(src / f"{emotion}.wav", dst / f"{emotion}.wav")
        meta = src / f"{emotion}.meta.json"
        if meta.is_file():
            shutil.copyfile(meta, dst / f"{emotion}.meta.json")
    if transcript:
        (dst / "neutral.reference.txt").write_text(transcript, encoding="utf-8")

    reference_texts = _reference_texts()
    registered = []
    # Registration is the slow half -- one HTTP round trip per clip, and the
    # server transcodes and writes a sidecar for each. A 13-archetype pool is
    # 208 of them, which is long enough that a caller with no per-clip signal
    # looks like it has hung.
    for emotion in ([] if breeze else available):
        text = transcript if emotion == "neutral" else reference_texts.get(emotion, "")
        voice_name = voice_paths.registry_name(dst_book, dst_category, dst_name, emotion)
        tts.register_voice(name=voice_name, audio_path=dst / f"{emotion}.wav", reference_text=text)
        registered.append(voice_name)
        report(f"{dst_name}: registered {emotion} ({len(registered)}/{len(available)})",
               clip=len(registered), clip_total=len(available), pack=dst_name)
    report(f"{dst_name}: registered {len(registered)} clip(s)." if not breeze
           else f"{dst_name}: copied (Breeze reads the clip and its transcript from disk).")

    source_manifest = read_manifest(src, src_book, src_category, src_name)
    seed = source_manifest.get("voice_seed")
    manifest = write_manifest(
        dst_book, dst_category, dst_name, character, source="imported",
        imported_from={"root": str(src_root), "book": src_book,
                       "category": src_category, "name": src_name},
    )
    # The seed travels with the voice. It is the identity's reproducible
    # anchor: without it a later Regenerate draws a different voice and the
    # character silently changes mid-book.
    if seed is not None:
        manifest["voice_seed"] = seed
        manifest["instruct"] = manifest.get("instruct") or source_manifest.get("instruct")
        manifest["instruct_inputs"] = manifest.get("instruct_inputs") or source_manifest.get("instruct_inputs")
        fileio.atomic_write_text(manifest_path(dst), json.dumps(manifest, indent=2, ensure_ascii=False))
        seed_registry.mark_used(seed, owner=voice_paths.registry_name(dst_book, dst_category, dst_name, "neutral"))

    return {"character": dst_name, "imported": available, "registered": registered,
            "seed": seed, "manifest": manifest,
            "source": {"root": str(src_root), "book": src_book,
                       "category": src_category, "name": src_name}}


# The two halves of a project's shared, non-book-specific voice material.
# Separately importable because they are separately useful: the emotion
# references are two identities x 15 emotions that every book converts from
# and are the most reusable thing in the pipeline, while the archetypes are 13
# full narration-ready voices that only matter once a cast has been tiered.
POOL_CATEGORIES = (voice_paths.GENERIC_VOICES, voice_paths.EMOTION_REFERENCES)


def pool_categories(backend: str = None) -> tuple:
    """POOL_CATEGORIES that exist for `backend`: Breeze has no emotion
    references (nothing is converted), only the archetype voices."""
    if audio_backend.resolve(backend) != audio_backend.DEFAULT:
        return (voice_paths.GENERIC_VOICES,)
    return POOL_CATEGORIES


def import_pool(src_root: Path, src_book: str, dst_book: str, *, categories=None,
                progress_callback=None, cancel_event=None) -> dict:
    """Import another project's shared voice pool.

    `categories` selects which halves to take, defaulting to both -- see
    POOL_CATEGORIES. This is what lets a new book skip generation entirely.
    The pool is duplicated per book by an explicit earlier decision (see
    voice_paths.py) rather than shared globally, so "reuse" here means a real
    copy under the new book's name, not a reference.
    """
    src_root = Path(src_root)
    wanted = [c for c in (categories or POOL_CATEGORIES) if c in pool_categories()]
    # Refuse an empty source rather than reporting a successful import of
    # nothing. The first real use of this pointed one directory too high --
    # <project> instead of <project>/voices -- and got back
    # {"imported": [], "failed": []}, which the UI showed as "done". Nothing
    # was wrong except that nothing had happened.
    present = [c for c in wanted if (src_root / src_book / c).is_dir()]
    if not present:
        raise FileNotFoundError(
            f"No {' or '.join(wanted)} under {src_root / src_book}. Expected a voices root "
            f"holding <book>/<category>/<name>/ -- inside a project that is "
            f"<project>/voices, not the project folder itself.")
    done, failed = [], []
    folders = [(c, f) for c in present
               for f in sorted(p for p in (src_root / src_book / c).iterdir() if p.is_dir())]
    # The bar counts CLIPS, not packs. Registration is one HTTP round trip per
    # clip and a 13-archetype pool is ~208 of them, so a per-pack bar sits
    # still for a minute at a time -- which reads as hung, and was reported as
    # exactly that. Counting what is actually on disk rather than the expected
    # set, because an incomplete source pack would otherwise overstate the total.
    total = sum(len([e for e in expected_clips(c) if (f / f"{e}.wav").is_file()])
                for c, f in folders) or len(folders)
    seen = 0

    def pool_progress(event):
        """Translate a pack's per-clip event into pool-level progress."""
        nonlocal seen
        if progress_callback is None:
            return
        if event.get("clip") is not None:
            seen += 1
            progress_callback({**event, "current": seen, "total": total})
        else:
            progress_callback(event)

    if progress_callback:
        progress_callback({"message": f"Importing {len(folders)} pack(s) "
                                      f"({total} clip(s)) from {src_book}...",
                           "current": 0, "total": total})
    for category in present:
        base = src_root / src_book / category
        for folder in sorted(p for p in base.iterdir() if p.is_dir()):
            if cancel_event is not None and cancel_event.is_set():
                if progress_callback:
                    progress_callback({"message": "Cancelled -- stopping after the current pack."})
                return {"imported": done, "failed": failed, "cancelled": True}
            try:
                result = import_pack(src_root, src_book, category, folder.name,
                                     dst_book, category, folder.name,
                                     progress_callback=pool_progress)
                done.append({"category": category, "name": folder.name,
                             "clips": len(result["imported"])})
                if progress_callback:
                    progress_callback({
                        "message": f"{folder.name}: {len(result['imported'])} clip(s) imported.",
                        "current": seen, "total": total,
                        # So the panel can fill in as packs land, instead of
                        # staying empty until the whole pool is finished.
                        "imported_pack": {"category": category, "name": folder.name},
                    })
            except Exception as e:
                failed.append({"category": category, "name": folder.name, "error": repr(e)})
                if progress_callback:
                    progress_callback({"message": f"{folder.name}: failed ({e!r})",
                                       "current": seen, "total": total})
    return {"imported": done, "failed": failed, "cancelled": False}
