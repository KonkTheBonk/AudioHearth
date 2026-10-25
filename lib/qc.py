"""Whole-book quality-control pass over rendered narration.

The per-chapter "Check doubled" button answers one question about one
chapter, which means answering it for a 61-chapter book is 61 clicks and 61
readings of the result. This runs every check across every chapter in one
sequence and reports once.

Two phases, in this order for a reason:

  1. A cheap status sweep classifies each chapter. A chapter that still
     needs rendering is EXCLUDED from phase 2 -- inspecting audio that is
     about to be replaced wastes the expensive half of the pass and fills
     the report with findings that will not survive the re-render.
  2. The expensive audio checks run over the chapters that are actually
     finished, in sequence.

Adding a check later is meant to be a one-entry change: append to
GATE_CHECKS (cheap, decides whether a chapter is worth inspecting) or to
AUDIO_CHECKS (expensive, runs per finished chapter). Nothing else needs to
know the check exists -- the runner, the progress reporting, the API shape
and the UI all iterate the registries.

Report only. Nothing here regenerates, deletes or rewrites anything; the
doubling rule in particular is validated against a small number of
confirmed positives, so acting on it automatically would pay for false
positives invisibly.
"""
import difflib
import json
from datetime import datetime, timezone

import audio_backend
import audio_qc
import clip_ending
import validation
import character_modeling
import fileio
import narration


# -- phase 1: cheap checks, straight off chapter_status ----------------------

def _check_not_rendered(status: dict) -> dict | None:
    if status["status"] in ("done", "partial"):
        return None
    labels = {
        "not_chunked": "no script yet -- run scene chunking",
        "needs_rechunk": "script is on the older schema -- re-chunk it",
        "tts_unreachable": "TTS server unreachable, so this chapter could not be assessed",
        "pending": "nothing rendered yet",
    }
    return {"detail": labels.get(status["status"], status["status"])}


def _check_incomplete(status: dict) -> dict | None:
    done, total = status.get("done_chunks", 0), status.get("total_chunks", 0)
    if total and done < total:
        return {"detail": f"{total - done} of {total} chunk(s) not rendered", "count": total - done}
    return None


def _check_failed_chunks(status: dict) -> dict | None:
    failed = status.get("failed_chunks") or []
    if not failed:
        return None
    return {"detail": f"{len(failed)} chunk(s) failed to render", "count": len(failed),
            "indices": [f["index"] for f in failed[:20]]}


def _check_skipped_lines(status: dict) -> dict | None:
    """Lines whose speaker resolves to no character. These are dropped
    silently and do NOT show up in the chunk ratio -- both sides of it
    shrink together -- so a chapter can look complete while missing
    dialogue. Reported as a problem even on an otherwise-finished chapter."""
    unmatched = status.get("unmatched") or {}
    if not unmatched:
        return None
    total = sum(unmatched.values())
    return {"detail": f"{total} line(s) skipped -- no voice for {', '.join(sorted(unmatched))}",
            "count": total, "speakers": sorted(unmatched)}


# `severity` separates "something is wrong" from "worth knowing before you
# press a button". The stale-clip count is the latter: re-synthesis under a
# changed chunk window is a documented, deliberate trade (see narration.py's
# MIN_CHUNK_CHARS note), not a defect -- but it is invisible everywhere else,
# because the chapter still legitimately reports "done".
def _check_stale_accept(status: dict) -> dict | None:
    """A finished flag whose chapter has changed since it was set.

    The flag hides a chapter from generation AND from QC. Left unguarded, a
    re-chunk or an accepted rewrite means it is hiding DIFFERENT content than
    the one that was judged -- permanently, with no way to notice. Reported
    so the decision can be remade rather than silently inherited.
    """
    if not status.get("accepted_stale"):
        return None
    return {"detail": "marked finished, but the script has changed since -- the chapter is being "
                      "judged as done against content nobody looked at. Re-confirm or unmark it.",
            "count": 1}


def _check_stale_patch(status: dict) -> dict | None:
    """Accepted rewrite entries the chapter can no longer apply.

    script_enhancement.flatten() refuses to apply an entry whose line no
    longer hashes to what it was computed against -- correct, because
    applying by index alone would rewrite the WRONG line. But the refusal
    was silent: the chapter falls back to its pristine text, renders without
    error, and reports done. "Feck" comes back and nothing says so.

    Reported rather than blocking: the pristine text is still valid audio,
    just not what was asked for, and re-rendering will not fix it. The fix
    is to re-run the rewrite pass against the current script.
    """
    stale = status.get("stale_patch") or []
    if not stale:
        return None
    return {"detail": f"{len(stale)} accepted rewrite edit(s) no longer apply -- this chapter is "
                      f"narrating its original text where the pass was meant to change it. Re-run the "
                      f"rewrite pass; re-rendering will not fix it.",
            "count": len(stale), "indices": stale[:20]}


def _check_script_coverage(status: dict) -> dict | None:
    """Source text the script never accounted for.

    Scene chunking can return a response that parses perfectly, carries
    plausible speakers and sensible emotions, and has silently dropped a
    speech. Measured on a real two-book run before the chunker validated its
    own output: 13 of 58 units were missing runs of 10 to 29 consecutive
    prose words -- whole lines of dialogue absent from a book about to be
    narrated.

    Recomputed from the script and the source rather than read from a log,
    so it is accurate for scripts produced before any of this existed and
    cannot be defeated by the run that caused it failing to record anything.

    Reported, never blocking, and deliberately actionable: the fix is to
    re-chunk the named chapter, which the chapter list already offers per
    chapter. Re-rendering will not help -- the words are not in the script
    to render.

    Measured on the PRISTINE script, the chunker's own output (issue #48).
    Measured on the narrated text, a rewrite that dropped words read as the
    chunker's gap and offered Re-chunk -- on Brightblade, all 6 findings --
    which discards the accepted rewrites and every speaker fix while the
    rewrite pass would put the damage straight back. That case is
    _check_rewrite_coverage's.
    """
    gaps = status.get("missing_text") or []
    if not gaps:
        return None
    return {"detail": _gap_detail(gaps, "of the book are missing from this chapter's script")
                      + " -- the chunker left them out; re-chunk this chapter to recover them",
            "action": "rechunk", "labels": [status.get("label")]}


def _check_rewrite_coverage(status: dict) -> dict | None:
    """Words the chunker's script has and the narrated text does not: an
    accepted rewrite removed them (issue #48).

    validation.rewrite_problems now keeps such an edit out at generation and
    in flatten() (#46), so this is the net under that one. No Re-chunk here:
    the script is complete, and re-chunking would throw away the rewrites
    and speaker fixes without touching the pass that caused it.
    """
    gaps = status.get("rewrite_lost") or []
    if not gaps:
        return None
    return {"detail": _gap_detail(gaps, "are in this chapter's script but not in what gets narrated")
                      + " -- an accepted rewrite removed them. Review or re-run the rewrite pass "
                        "for this chapter; re-chunking would not help."}


def _gap_detail(gaps: list, what: str) -> str:
    longest = gaps[0]
    return (f"{len(longest.split())} consecutive words {what} (\u201c{longest[:80]}\u2026\u201d)"
            + (f", plus {len(gaps) - 1} shorter gap(s)" if len(gaps) > 1 else ""))


GATE_CHECKS = [
    {"id": "not_rendered", "label": "Not rendered", "severity": "warn", "blocks_audio_checks": True, "run": _check_not_rendered},
    {"id": "incomplete", "label": "Incomplete render", "severity": "warn", "blocks_audio_checks": True, "run": _check_incomplete},
    {"id": "failed_chunks", "label": "Failed chunks", "severity": "warn", "blocks_audio_checks": True, "run": _check_failed_chunks},
    # Deliberately does NOT block: the audio that exists is still worth
    # inspecting, and the missing lines are a script-side problem.
    {"id": "skipped_lines", "label": "Skipped lines", "severity": "warn", "blocks_audio_checks": False, "run": _check_skipped_lines},
    {"id": "stale_patch", "label": "Rewrite edits no longer applied", "severity": "warn",
     "blocks_audio_checks": False, "run": _check_stale_patch},
    {"id": "stale_accept", "label": "Finished flag out of date", "severity": "warn",
     "blocks_audio_checks": False, "run": _check_stale_accept},
    # Does not block: the audio that exists is fine, it is simply incomplete,
    # and no amount of re-rendering adds words the script never had.
    {"id": "script_coverage", "label": "Text missing from the script", "severity": "warn",
     "blocks_audio_checks": False, "run": _check_script_coverage},
    {"id": "rewrite_coverage", "label": "Text removed by a rewrite", "severity": "warn",
     "blocks_audio_checks": False, "run": _check_rewrite_coverage},
]


# -- phase 2: expensive checks, one finished chapter at a time ---------------

def _check_doubled(ctx: dict) -> dict | None:
    """Clips that say their text twice. The runaway length cap cannot catch
    these: doubling a short clip still leaves it under its ceiling."""
    flagged = audio_qc.find_doubled(ctx["units"], ctx["clip_path_for"])
    if not flagged:
        return None
    return {
        "detail": f"{len(flagged)} clip(s) appear to say their text twice",
        "count": len(flagged),
        "items": [{"index": f["index"], "text": f["text"]} for f in flagged[:20]],
    }


def _check_stale_clips(ctx: dict) -> dict | None:
    """Units whose CURRENT text/voice/seed has no rendered clip.

    This is the honest "would re-rendering do anything?" answer, and it is
    not the same as the chapter's status. chapter_status has a fast path
    that trusts a manifest covering its own recorded total, so a chapter
    whose script or cast has since changed still reports "done, 320/320"
    while a re-render would in fact regenerate part of it. Measured on this
    book: 61 chapters all reading done, with ~1,560 units across them having
    no clip for their current text.
    """
    missing = len(ctx["units"]) - ctx["clips_resolved"]
    if missing <= 0:
        return None
    return {"detail": f"{missing} of {len(ctx['units'])} chunk(s) would be re-synthesized if this "
                      f"chapter is regenerated -- their current text has no matching clip, usually "
                      f"because the chapter was rendered under a different chunk window "
                      f"(the narration chunk floor -- AUDIOBOOK_MIN_CHUNK_CHARS, or the "
                      f"project's stored value)",
            "count": missing}


def _check_clip_endings(ctx: dict) -> dict | None:
    """Clips that end in a burst of noise after the line (lib/clip_ending.py)
    -- "Repair clip endings" renders them again on other seeds. Breeze only:
    the rule was measured on Breeze clips, and only Breeze can repair them."""
    if audio_backend.active() != "breeze":
        return None
    flagged = []
    for unit in ctx["units"]:
        path = ctx["clip_path_for"](unit["index"])
        found = clip_ending.check_file(path) if path else None
        if found:
            flagged.append({"index": unit["index"], "text": unit["text"], **found})
    if not flagged:
        return None
    return {"detail": f"{len(flagged)} clip(s) end in a burst of noise after the line",
            "count": len(flagged), "items": flagged[:20]}


AUDIO_CHECKS = [
    {"id": "stale_clips", "label": "Would be re-synthesized", "severity": "info", "run": _check_stale_clips},
    {"id": "doubled_clips", "label": "Doubled clips", "severity": "warn", "run": _check_doubled},
    {"id": "clip_endings", "label": "Noise at clip ends", "severity": "warn", "run": _check_clip_endings},
]


def describe() -> list:
    """What this pass runs, for the UI to explain itself without hardcoding."""
    return [{"id": c["id"], "label": c["label"], "severity": c["severity"], "phase": phase}
            for phase, checks in (("status", GATE_CHECKS), ("audio", AUDIO_CHECKS))
            for c in checks]


def measure_coverage(vault_path, book_name: str, label: str, source: str) -> dict:
    """{missing_text, rewrite_lost} for one unit; {} when it has no usable script.

    Two comparisons, so each gap is blamed on what caused it: the source
    against the chunker's own script, then that script against the narrated
    (flattened) text.
    """
    try:
        pristine = narration._read_script(vault_path, book_name, label, pristine=True)
        narrated = narration._read_script(vault_path, book_name, label)
    except Exception:
        return {}         # not chunked yet, or an older schema
    chunked = _joined(pristine)
    return {"missing_text": _long_gaps(source, chunked), "rewrite_lost": _dropped_runs(chunked, _joined(narrated))}


def _joined(lines: list) -> str:
    return " ".join(str(l.get("text") or "") for l in lines)


def _long_gaps(source: str, produced: str) -> list:
    return [g for g in validation.missing_runs(source, produced) if len(g.split()) > validation.MAX_MISSING_RUN]


def _dropped_runs(chunked: str, narrated: str) -> list:
    """Runs a rewrite removed with nothing in their place, longest first.

    Not missing_runs: a rewrite REPLACES words all the time (a dialect line
    spelled out in plain English), and only the words it removed beyond what
    it put back are lost -- validation.rewrite_problems' rule, per chapter.
    """
    src, out = validation.prose_words(chunked), validation.prose_words(narrated)
    runs = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, src, out, autojunk=False).get_opcodes():
        if tag in ("delete", "replace") and (i2 - i1) - (j2 - j1) > validation.MAX_MISSING_RUN:
            runs.append(" ".join(src[i1:i2]))
    return sorted(runs, key=lambda g: -len(g.split()))


def run_pass(vault_path, book_name: str, text: str, chapters: list, characters: list, *,
             progress_callback=None, cancel_event=None) -> dict:
    """Run every check over every chapter. Returns one report.

    Sequential on purpose: the audio checks are numpy over local files with
    no network involved, and running them one chapter at a time keeps the
    progress meaningful and cancellation immediate.
    """
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    # read from chapter_status below, which already resolves staleness
    statuses = narration.book_narration_status(text, chapters, characters, vault_path, book_name)

    # Measured here rather than inside the check, which only receives a
    # status dict: coverage needs the source span, and this is the one place
    # holding both the text and the units.
    spans = {u["label"]: (u["start"], u["end"])
             for u in character_modeling.merge_short_chapters(chapters, text=text)}
    for status in statuses:
        span = spans.get(status.get("label"))
        if not span:
            continue
        status.update(measure_coverage(vault_path, book_name, status["label"], text[span[0]:span[1]]))

    report(f"Checking {len(statuses)} chapter(s)...", current=0, total=len(statuses))

    results, inspectable = [], []
    for status in statuses:
        problems, blocked = [], False
        for check in GATE_CHECKS:
            found = check["run"](status)
            if found:
                problems.append({"check": check["id"], "label": check["label"],
                                 "severity": check["severity"], **found})
                blocked = blocked or check["blocks_audio_checks"]
        is_finished = status.get("accepted", False)
        entry = {"label": status["label"], "status": status["status"], "finished": is_finished,
                 "done_chunks": status.get("done_chunks", 0), "total_chunks": status.get("total_chunks", 0),
                 "problems": [] if is_finished else problems, "checked_audio": False, "clips_resolved": 0}
        results.append(entry)
        # A finished chapter is excluded from the expensive phase and from
        # every count. The flag means "I have listened to this and I am not
        # going back", so reporting findings for it is noise that hides the
        # findings that still matter.
        if is_finished:
            continue
        if not blocked and status["status"] in ("done", "partial") and status.get("done_chunks"):
            inspectable.append(entry)

    needs_render = [r["label"] for r in results if any(p["check"] in
                    {"not_rendered", "incomplete", "failed_chunks"} for p in r["problems"])]
    # `inspectable` is built AFTER the `if is_finished: continue` guard above,
    # so its contents are precisely the chapters NOT marked finished. Calling
    # them "finished" said the opposite of what the code does, four lines
    # below the comment explaining the exclusion.
    skipped_finished = sum(1 for r in results if r["finished"])
    report(f"{len(needs_render)} chapter(s) need re-rendering; inspecting {len(inspectable)} rendered chapter(s)"
           + (f" ({skipped_finished} marked finished, skipped)" if skipped_finished else "") + ".")

    registered = None
    try:
        registered = narration._registered_voices()
    except Exception as e:
        report(f"TTS registry unreachable ({e}) -- audio checks skipped.")
        inspectable = []

    for i, entry in enumerate(inspectable, start=1):
        if cancel_event is not None and cancel_event.is_set():
            report("QC pass cancelled.")
            break
        label = entry["label"]
        report(f"[{i}/{len(inspectable)}] {label}", current=i, total=len(inspectable))
        try:
            lines = narration._read_script(vault_path, book_name, label)
        except narration.ChapterNotReadyError:
            continue
        units = narration.resolve_chapter_units(book_name, label, lines, characters, registered)["units"]
        # By content hash, never by index -- see narration.rendered_clip_paths.
        clips = narration.rendered_clip_paths(vault_path, book_name, label, units)
        entry["clips_resolved"] = len(clips)
        ctx = {"label": label, "units": units, "clip_path_for": clips.get,
               "clips_resolved": len(clips)}
        for check in AUDIO_CHECKS:
            found = check["run"](ctx)
            if found:
                entry["problems"].append({"check": check["id"], "label": check["label"],
                                          "severity": check["severity"], **found})
        entry["checked_audio"] = True

    flagged = [r for r in results if any(p["severity"] == "warn" for p in r["problems"])]
    informational = [r for r in results if r["problems"] and r not in flagged]
    excluded = [r["label"] for r in results if r["finished"]]
    summary = {
        "chapters": len(results),
        "excluded_finished": len(excluded),
        "audio_checked": sum(1 for r in results if r["checked_audio"]),
        "needs_render": needs_render,
        "clean": len(results) - len(flagged) - len(informational) - len(excluded),
        "flagged": len(flagged),
        "informational": len(informational),
        "by_check": {c["id"]: sum(1 for r in results for p in r["problems"] if p["check"] == c["id"])
                     for c in GATE_CHECKS + AUDIO_CHECKS},
    }
    report(f"QC pass done: {summary['clean']} clean, {summary['flagged']} with problems, "
           f"{summary['informational']} with notes only.")
    return {"summary": summary, "chapters": results, "checks": describe()}


# The last finished pass, per book and per backend (#43): it decodes the whole
# book, and lived only in the job's memory -- a restart, routine here, threw
# it away. Also what a read-only visitor reads: they cannot start a pass.
REPORT_FILE = "qc-report.json"


def report_path(vault_path, book_name: str):
    return narration._narration_dir(vault_path, book_name) / REPORT_FILE


def save_report(vault_path, book_name: str, result: dict) -> None:
    path = report_path(vault_path, book_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(path, json.dumps({**result, "finished_at": datetime.now(timezone.utc).isoformat()},
                                              indent=2, ensure_ascii=False))


def load_report(vault_path, book_name: str) -> "dict | None":
    try:
        data = json.loads(report_path(vault_path, book_name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("chapters"), list) else None


def _recount(report: dict) -> None:
    """The summary's counts after chapters' problems changed (the interface's
    recountQc, kept in step with it)."""
    chapters, summary = report["chapters"], report.setdefault("summary", {})
    flagged = [c for c in chapters if any(p.get("severity") == "warn" for p in c.get("problems", []))]
    notes = [c for c in chapters if c.get("problems") and c not in flagged]
    summary["flagged"], summary["informational"] = len(flagged), len(notes)
    summary["clean"] = summary.get("chapters", len(chapters)) - len(flagged) - len(notes) - (summary.get("excluded_finished") or 0)
    summary["by_check"] = {check: sum(1 for c in chapters for p in c.get("problems", []) if p.get("check") == check)
                           for check in summary.get("by_check") or {}}


def apply_repair(vault_path, book_name: str, repair: dict) -> bool:
    """A finished clip-endings repair, applied to the saved report the way the
    interface applies it to the one on screen: each chapter's clip_endings
    finding becomes the clips that are still noisy, if any. Returns whether a
    report was updated."""
    report = load_report(vault_path, book_name)
    if report is None or repair.get("cancelled"):
        return False
    kept = repair.get("kept") or []
    for chapter in report["chapters"]:
        problems = chapter.get("problems") or []
        old = next((p for p in problems if p.get("check") == "clip_endings"), None)
        problems = [p for p in problems if p.get("check") != "clip_endings"]
        still = [k for k in kept if k.get("label") == chapter.get("label")]
        if old and still:
            problems.append({**old, "kept": True, "count": len(still), "items": still,
                             "detail": f"{len(still)} clip(s) still end in noise on every seed tried"})
        chapter["problems"] = problems
    _recount(report)
    path = report_path(vault_path, book_name)
    fileio.atomic_write_text(path, json.dumps({**report, "repaired_at": datetime.now(timezone.utc).isoformat()},
                                              indent=2, ensure_ascii=False))
    return True
