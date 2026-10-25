"""Changes Phase B may only PROPOSE for the frozen cast (2026-10-10).

Every character already in characters.json is frozen: a re-extraction grows
its aliases, chapters and description, but never renames it, drops it, merges
it or changes its sex or age -- the last two re-cast a voice
(breeze_casting.needs_cast compares the age and sex a design was cast from),
so they are the user's call. What the extraction would have done instead is
recorded here, one entry per proposal, for the Cast tab to Apply or Dismiss:

    {"id", "kind": "identity" | "duplicate" | "link", "status": "open" | "applied" | "dismissed",
     "created_at", ...kind fields}

    identity   {"name", "field": "sex" | "age", "current", "proposed"}
    duplicate  {"names": [a, b], "evidence"}   two frozen characters that look like one person
    link       {"name", "candidate", "evidence"}   a new character that looks like a frozen one
    narrator   {"name", "proposed": {sex, age, voice_description}, "current", "summary"}
               the voiced Narrator's identity read from the book (narrator_analysis)

A proposal is keyed by what it proposes, so a later run that finds the same
thing again neither duplicates it nor reopens one the user dismissed. For sex
and age that is what the value means for casting (identity_class), not its
wording: every consolidation words an age afresh, and "twenty-something" ->
"in his twenties" -> "a 55-year-old in a 20s body" came back after each
dismissal, on every chapter append (Reluctantly Isekai'd, 2026-10-23).
Lives beside characters.json (LLM data); text-only, shared by both backends.
"""
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import fileio
import vault
import voice_instruct

KINDS = ("identity", "duplicate", "link", "narrator")
FILE = "cast_proposals.json"


def path(vault_path: Path, book_name: str) -> Path:
    return vault.book_dir(vault_path, book_name) / FILE


def read(vault_path: Path, book_name: str) -> list:
    try:
        data = json.loads(path(vault_path, book_name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [p for p in data if isinstance(p, dict)] if isinstance(data, list) else []


def open_ones(vault_path: Path, book_name: str) -> list:
    return [p for p in read(vault_path, book_name) if p.get("status") == "open"]


_FEMALE = re.compile(r"\b(?:female|woman|women|girl|lady|feminine)\b", re.I)
_MALE = re.compile(r"\b(?:male|man|men|boy|masculine)\b", re.I)
_ADULT = re.compile(r"\badult\b|\bgrown\b", re.I)
_NOT_ADULT = re.compile(r"\bchild|\bteen|\bkid\b|\byouth\b", re.I)
ADULT_BUCKETS = {"young_adult", "middle_aged", "senior"}


def identity_class(field: str, value) -> "str | None":
    """What a sex or age value means for casting: "male" / "female", or the
    age bucket voices are cast from -- or "adult", any of the adult buckets.
    None when the text states none, or several ("55 (previously) / 20s
    (current body)")."""
    text = str(value or "")
    if field == "age":
        bucket = voice_instruct.age_bucket_of(text)
        if bucket or not _ADULT.search(text) or _NOT_ADULT.search(text):
            return bucket
        return "adult"
    if field == "sex":
        female, male = bool(_FEMALE.search(text)), bool(_MALE.search(text))
        return "female" if female and not male else "male" if male and not female else None
    return None


def casts_differently(field: str, current, proposed) -> bool:
    """A fresh reading worth proposing over the current value: it states one
    class, and that class says more than the current one, or contradicts it.
    The same bucket reworded, a reading of several, or a vaguer "adult" for a
    middle-aged character is not; "elderly" for an "adult" is."""
    new, old = identity_class(field, proposed), identity_class(field, current)
    if new is None or new == old:
        return False
    if new == "adult":
        return old is None or old not in ADULT_BUCKETS
    return True


def key(proposal: dict) -> tuple:
    kind = proposal.get("kind")
    if kind == "identity":
        field, proposed = proposal.get("field"), proposal.get("proposed")
        return kind, proposal.get("name"), field, identity_class(field, proposed) or str(proposed)
    if kind == "duplicate":
        return (kind, *sorted(proposal.get("names") or []))
    if kind == "narrator":
        return kind, proposal.get("name"), json.dumps(proposal.get("proposed"), sort_keys=True)
    return kind, proposal.get("name"), proposal.get("candidate")


def _same_subject(a: dict, b: dict) -> bool:
    """Two readings of one thing, of which only the latest is offered."""
    if a.get("kind") != b.get("kind") or a.get("name") != b.get("name"):
        return False
    return a.get("kind") == "narrator" or (a.get("kind") == "identity" and a.get("field") == b.get("field"))


def add(vault_path: Path, book_name: str, proposals: list) -> int:
    """Record new proposals; returns how many were new. One already recorded
    (any status) is left alone. A new identity reading supersedes an OPEN one
    for the same character and field with another value: only the latest
    reading is offered -- and when the user already dismissed that latest
    value, nothing is (review 2026-10-13: the older one stayed open)."""
    if not proposals:
        return 0
    target = path(vault_path, book_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    with fileio.path_lock(target):
        existing = read(vault_path, book_name)
        known = {key(p) for p in existing}
        added = 0
        superseded = 0
        for proposal in proposals:
            if proposal.get("kind") not in KINDS:
                continue
            if proposal["kind"] in ("identity", "narrator"):
                kept = [p for p in existing
                        if not (p.get("status") == "open" and _same_subject(p, proposal) and key(p) != key(proposal))]
                superseded += len(existing) - len(kept)
                existing = kept
                known = {key(p) for p in existing}
            if key(proposal) in known:
                continue
            existing.append({"id": uuid.uuid4().hex[:12], **proposal, "status": "open",
                             "created_at": datetime.now(timezone.utc).isoformat()})
            known.add(key(proposal))
            added += 1
        if added or superseded:
            fileio.atomic_write_text(target, json.dumps(existing, indent=2, ensure_ascii=False))
    return added


def set_status(vault_path: Path, book_name: str, proposal_id: str, status: str) -> dict | None:
    """Mark one proposal applied or dismissed; the updated entry, or None."""
    if status not in ("applied", "dismissed", "open"):
        raise ValueError(f"unknown status {status!r}")
    target = path(vault_path, book_name)
    with fileio.path_lock(target):
        proposals = read(vault_path, book_name)
        hit = next((p for p in proposals if p.get("id") == proposal_id), None)
        if hit is None:
            return None
        hit["status"] = status
        hit["resolved_at"] = datetime.now(timezone.utc).isoformat()
        fileio.atomic_write_text(target, json.dumps(proposals, indent=2, ensure_ascii=False))
    return hit


def resolve_merged(vault_path: Path, book_name: str, names: list) -> int:
    """After a merge of `names` into one character: every open duplicate or
    link proposal among them is done. Returns how many were closed."""
    merged = set(names)
    target = path(vault_path, book_name)
    if not target.is_file():
        return 0
    with fileio.path_lock(target):
        proposals = read(vault_path, book_name)
        closed = 0
        for p in proposals:
            if p.get("status") != "open":
                continue
            involved = set(p.get("names") or []) if p.get("kind") == "duplicate" else \
                {p.get("name"), p.get("candidate")} if p.get("kind") == "link" else set()
            if involved and involved <= merged:
                p["status"] = "applied"
                p["resolved_at"] = datetime.now(timezone.utc).isoformat()
                closed += 1
        if closed:
            fileio.atomic_write_text(target, json.dumps(proposals, indent=2, ensure_ascii=False))
    return closed
