"""Background noise in rendered narration: measure it, and silence it in pauses.

What the problem is (found by ear on Zenith's first Breeze render, 2026-10-03):
many clips carry a faint noise bed in their pauses (about -50 to -57 dBFS),
others are near digital silence (-100 to -118). Neither is audible on its own;
the ear catches the SWITCH -- a clean clip followed by a noisy one turns the
background on mid-sentence. Speech masks the bed, so it only matters in pauses.

What fixes it, and what did not:
  * a constant room-tone bed under everything removes the switch, and was
    judged clearly worse by ear;
  * ffmpeg afftdn / anlmdn and RNNoise (arnndn) barely moved the pauses of the
    noisy clips (anlmdn crashed ffmpeg outright);
  * silencing the pauses themselves -- this module's gate -- took every pause
    to digital silence with the speech untouched (loud frames changed: 0-1.3%,
    all at fade edges), and was confirmed by ear.

A PAUSE is a run of at least MIN_PAUSE_S of 10 ms frames below both
GATE_ABS_DB and (the clip's speech level - GATE_REL_DB). The same definition
drives the measurement and the gate, so "noisy" means exactly "has a pause the
gate would silence that is not silent yet". Speech level = the 95th percentile
of frame levels.

The report is saved next to the book's narration (noise_report.json), because
a QC result that lives only in a job's memory dies with the server (#43).
"""
import json
import shutil
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

import errlog
import fileio
import narration

FRAME_S = 0.01
MIN_PAUSE_S = 0.08
FADE_S = 0.025
GATE_ABS_DB = -45.0
GATE_REL_DB = 30.0
# A pause quieter than this is silence already; louder is a noise bed. The two
# populations measured on Zenith sit at -50..-57 and -100..-118 -- nothing near
# the line.
NOISY_PAUSE_DB = -70.0
SILENT_DB = -150.0
BACKUP_DIR = "_pause_gate_originals"
REPORT_NAME = "noise_report.json"
WORKERS = 8


def _read(path: Path) -> tuple:
    with wave.open(str(path), "rb") as w:
        params = w.getparams()
        if params.sampwidth != 2:
            raise ValueError(f"{path.name}: {8 * params.sampwidth}-bit audio, expected 16-bit")
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    if params.nchannels > 1:
        x = x.reshape(-1, params.nchannels).mean(axis=1)
    return x, params


def _pause_frames(x: np.ndarray, rate: int) -> tuple:
    """(frame dB levels, boolean mask of frames inside a pause, frame length)."""
    n = max(1, int(rate * FRAME_S))
    frames = x[: len(x) // n * n].reshape(-1, n)
    if not len(frames):
        return np.array([]), np.array([], dtype=bool), n
    db = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) + 1e-12)
    quiet = db < min(GATE_ABS_DB, np.percentile(db, 95) - GATE_REL_DB)
    mask = np.zeros(len(db), dtype=bool)
    min_run = int(round(MIN_PAUSE_S / FRAME_S))
    i = 0
    while i < len(quiet):
        if quiet[i]:
            j = i
            while j < len(quiet) and quiet[j]:
                j += 1
            if j - i >= min_run:
                mask[i:j] = True
            i = j
        else:
            i += 1
    return db, mask, n


def measure_clip(path: Path) -> dict:
    """{"pause_db": median level of the clip's pauses (None = no pause long
    enough to judge), "pause_s": seconds of pause, "noisy": bool|None}."""
    x, params = _read(path)
    db, mask, _ = _pause_frames(x, params.framerate)
    if not mask.any():
        return {"pause_db": None, "pause_s": 0.0, "noisy": None}
    level = float(np.median(np.maximum(db[mask], SILENT_DB)))
    return {"pause_db": round(level, 1), "pause_s": round(mask.sum() * FRAME_S, 2),
            "noisy": level > NOISY_PAUSE_DB}


def gate_samples(x: np.ndarray, rate: int) -> tuple:
    """(x with its pauses faded to silence, share of the clip silenced).

    The ramps lie INSIDE each pause -- down over its first FADE_S, back up over
    its last -- so every sample outside a pause is returned exactly as it was.
    (A centred smoothing kernel, the first version, started fading ~12 ms
    before the pause, i.e. inside the word.) A pause shorter than two ramps is
    ramped down and up without reaching zero."""
    db, mask, n = _pause_frames(x, rate)
    if not mask.any():
        return x, 0.0
    gain = np.ones(len(x), dtype=np.float32)
    ramp = max(1, int(rate * FADE_S))
    edges = np.flatnonzero(np.diff(np.concatenate([[0], mask.astype(np.int8), [0]])))
    for start_frame, end_frame in zip(edges[::2], edges[1::2]):
        start, end = start_frame * n, min(end_frame * n, len(x))
        length = end - start
        r = min(ramp, length // 2)
        shape = np.zeros(length, dtype=np.float32)
        if r:
            shape[:r] = np.linspace(1, 0, r, endpoint=False)
            shape[length - r:] = np.linspace(0, 1, r, endpoint=False)
        gain[start:end] = shape
    return x * gain, float(mask.mean())


def gate_file(path: Path) -> float:
    """Silence the pauses of one wav in place (atomic). Returns the share silenced."""
    x, params = _read(path)
    y, share = gate_samples(x, params.framerate)
    tmp = path.with_suffix(".gating.wav")
    with wave.open(str(tmp), "wb") as w:
        w.setparams(params._replace(nchannels=1))
        w.writeframes((np.clip(y, -1, 1) * 32767).astype(np.int16).tobytes())
    tmp.replace(path)
    return share


# -- per chapter -----------------------------------------------------------------


def _chapter_clips(vault_path: Path, book_name: str, label: str, characters: list, registered: set) -> list:
    """[(unit, clip path)] in reading order, for the clips rendered for the
    chapter's current text."""
    try:
        lines = narration._read_script(vault_path, book_name, label)
    except narration.ChapterNotReadyError:
        return []
    units = narration.resolve_chapter_units(book_name, label, lines, characters, registered)["units"]
    paths = narration.rendered_clip_paths(vault_path, book_name, label, units)
    return [(u, paths[u["index"]]) for u in units if u["index"] in paths]


def report_path(vault_path: Path, book_name: str) -> Path:
    return narration._narration_dir(vault_path, book_name) / REPORT_NAME


def read_report(vault_path: Path, book_name: str) -> dict | None:
    path = report_path(vault_path, book_name)
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, ValueError):
        return None


def check(vault_path: Path, book_name: str, characters: list, labels: list, *,
          progress_callback=None, cancel_event=None) -> dict:
    """Measure every rendered clip of `labels`; save and return the report.

    Per chapter: clips judged, noisy ones, and SWITCHES -- consecutive judged
    clips where one is noisy and the other is not, which is what is audible."""
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    registered = narration._registered_voices()
    chapters, totals = [], {"clips": 0, "judged": 0, "noisy": 0, "switches": 0, "gated": 0}
    with ThreadPoolExecutor(WORKERS) as pool:
        for i, label in enumerate(labels, start=1):
            if cancel_event is not None and cancel_event.is_set():
                report("Noise check cancelled.")
                break
            clips = _chapter_clips(vault_path, book_name, label, characters, registered)
            if not clips:
                continue
            results = list(pool.map(lambda c: _safe_measure(c[1]), clips))
            states = [r["noisy"] for r in results if r and r["noisy"] is not None]
            switches = sum(1 for a, b in zip(states, states[1:]) if a != b)
            gated = _gated_indices(vault_path, book_name, label)
            entry = {
                "label": label, "clips": len(clips),
                "judged": len(states), "noisy": sum(states), "switches": switches,
                "gated": len(gated),
                "worst_pause_db": max((r["pause_db"] for r in results if r and r["pause_db"] is not None),
                                      default=None),
            }
            chapters.append(entry)
            for key in totals:
                totals[key] += entry[key]
            report(f"[{i}/{len(labels)}] {label}: {entry['noisy']} noisy of {entry['judged']} judged, "
                   f"{switches} switch(es)", current=i, total=len(labels))
    result = {"chapters": chapters, "totals": totals, "noisy_pause_db": NOISY_PAUSE_DB,
              "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    path = report_path(vault_path, book_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(path, json.dumps(result, indent=2))
    report(f"Checked {totals['clips']} clip(s) in {len(chapters)} chapter(s): {totals['noisy']} with a noise bed "
           f"in their pauses, {totals['switches']} clean/noisy switch(es).")
    return result


def _safe_measure(path: Path):
    try:
        return measure_clip(path)
    except Exception as e:
        errlog.record("noise_check", f"could not measure {path.name}", exc=e, path=str(path))
        return None


# -- the manifest flag -------------------------------------------------------------


def _manifest(vault_path: Path, book_name: str, label: str) -> tuple:
    path = narration._manifest_path(vault_path, book_name, label)
    try:
        return path, json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return path, None


def _gated_indices(vault_path: Path, book_name: str, label: str) -> set:
    _, manifest = _manifest(vault_path, book_name, label)
    return {c["index"] for c in (manifest or {}).get("chunks", []) if c.get("pause_gated")}


def _set_gated(vault_path: Path, book_name: str, label: str, indices: set, value: bool) -> None:
    """Mark (or unmark) the manifest entries whose clip file is `<index>.wav`.
    A re-render replaces an entry, so the mark disappears with the clip it was
    about -- which is what makes a later Denoise treat that clip as new."""
    path, manifest = _manifest(vault_path, book_name, label)
    if manifest is None or not indices:
        return
    with fileio.path_lock(path):
        for chunk in manifest.get("chunks", []):
            if chunk.get("index") in indices:
                if value:
                    chunk["pause_gated"] = True
                else:
                    chunk.pop("pause_gated", None)
        fileio.atomic_write_text(path, json.dumps(manifest, indent=2))


# -- denoise / restore ---------------------------------------------------------------


def denoise(vault_path: Path, book_name: str, characters: list, labels: list, *,
            progress_callback=None, cancel_event=None) -> dict:
    """Silence the pauses of every NOISY clip of `labels`, then re-assemble the
    chapters that changed.

    Clean clips are not touched, nor are clips already gated. Each original is
    kept in raw/_pause_gate_originals/ (restore() puts it back). Chapters
    marked finished are included: unlike re-assembly after a pacing change,
    this runs only because someone asked for it from the noise report.
    Nothing is re-rendered."""
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    registered = narration._registered_voices()
    changed, gated_total = [], 0
    with ThreadPoolExecutor(WORKERS) as pool:
        for i, label in enumerate(labels, start=1):
            if cancel_event is not None and cancel_event.is_set():
                report("Denoise cancelled -- chapters already done keep their changes.")
                break
            already = _gated_indices(vault_path, book_name, label)
            clips = [(u, p) for u, p in _chapter_clips(vault_path, book_name, label, characters, registered)
                     if int(p.stem) not in already]
            measured = list(pool.map(lambda c: _safe_measure(c[1]), clips))
            noisy = {p for (u, p), m in zip(clips, measured) if m and m["noisy"]}
            if not noisy:
                continue
            backup = narration._local_output_dir(book_name, label) / "raw" / BACKUP_DIR
            backup.mkdir(parents=True, exist_ok=True)
            for p in noisy:
                shutil.copy2(p, backup / p.name)
            list(pool.map(gate_file, noisy))
            _set_gated(vault_path, book_name, label, {int(p.stem) for p in noisy}, True)
            changed.append(label)
            gated_total += len(noisy)
            report(f"[{i}/{len(labels)}] {label}: silenced the pauses of {len(noisy)} clip(s)",
                   current=i, total=len(labels))
    result = {"gated": gated_total, "chapters": changed}
    if changed:
        report(f"Re-assembling {len(changed)} chapter(s)...")
        result["reassembly"] = narration.reassemble_chapters(
            vault_path, book_name, characters, changed, skip_finished=False,
            progress_callback=progress_callback, cancel_event=cancel_event)
    report(f"Denoised {gated_total} clip(s) in {len(changed)} chapter(s). Run Check noise levels again to confirm.")
    return result


def restore(vault_path: Path, book_name: str, characters: list, labels: list, *,
            progress_callback=None, cancel_event=None) -> dict:
    """Put the originals back for every gated clip of `labels`, and re-assemble."""
    restored, changed = 0, []
    for label in labels:
        if cancel_event is not None and cancel_event.is_set():
            break
        gated = _gated_indices(vault_path, book_name, label)
        raw = narration._local_output_dir(book_name, label) / "raw"
        back = {i for i in gated if (raw / BACKUP_DIR / f"{i:04d}.wav").is_file()}
        for i in back:
            # copyfile, not copy2: the restored clip must look NEWER than its
            # normalized copy, or the normalization cache keeps the gated one.
            shutil.copyfile(raw / BACKUP_DIR / f"{i:04d}.wav", raw / f"{i:04d}.wav")
        if back:
            _set_gated(vault_path, book_name, label, back, False)
            restored += len(back)
            changed.append(label)
    result = {"restored": restored, "chapters": changed}
    if changed:
        result["reassembly"] = narration.reassemble_chapters(
            vault_path, book_name, characters, changed, skip_finished=False,
            progress_callback=progress_callback, cancel_event=cancel_event)
    if progress_callback:
        progress_callback({"message": f"Restored {restored} original clip(s) in {len(changed)} chapter(s)."})
    return result
