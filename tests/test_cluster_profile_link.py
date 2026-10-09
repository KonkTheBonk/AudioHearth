"""A consolidated page must stay findable when B2 renames it.

    .venv/bin/python tests/test_cluster_profile_link.py

B1 names a cluster; B2 names the profile it consolidates, independently. The
two usually agree. Measured on a clean 61-cluster run, four did not:

    cluster 'Xiao'             -> page 'Madame Xiao'
    cluster 'Barabarattas'     -> page 'High Lord Barabarattas'
    cluster 'Jack Sanguis'     -> page 'Jax Sanguis'
    cluster 'Cai’Amanth a-Ull' -> page "Cai'Amanth a-Ull"   (curly -> straight)

Everything that looks a consolidated character up used to key on the CLUSTER's
name, so those four missed. Missing is not harmless:

  * phase_b_status reported them `pending` on a finished cook -- 57/61 forever,
    indistinguishable from a cook that genuinely did not finish;
  * skip_existing missed too and re-consolidated them on every later run,
    writing a SECOND page under whatever name it picked that time. One person,
    two profiles, two voices. The same vault had already accumulated T'lek
    beside T’lek this way.

The existing guard in run_phase_b only fires when the cluster name is already
established from a previous run, so it never engages on the run that creates
the mismatch, and every later run inherits it.
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import character_modeling as cm  # noqa: E402

# B2 asks the LLM pool how many calls it serves at once; never the live servers here.
cm.llm.parallel_slots = lambda *a, **k: 4

NOTE = """---
character: {name}
aliases: []
age: unknown
sex: female
voice_description: an old woman
---
She said something.
"""


def no_tts_guard():
    """run_phase_b refuses to start while the TTS server has a model resident.
    Correct in production; here it only makes the test depend on whether the
    machine happens to be narrating."""
    original = cm.resource_monitor.ensure_tts_not_loaded
    cm.resource_monitor.ensure_tts_not_loaded = lambda *a, **k: None
    return original


def vault_with(cluster_name, page_name, *, chapters=("Book 1 1",), profile_name=None):
    """A book whose cluster is named one thing and whose page is named another."""
    v = Path(tempfile.mkdtemp())
    for label in chapters:
        d = v / "book" / f"Chapter {label}"
        d.mkdir(parents=True)
        (d / f"{cm._safe_filename(cluster_name)}.md").write_text(
            NOTE.format(name=cluster_name), encoding="utf-8")

    notes = cm.read_character_notes(v, "book")
    cluster = {"canonical_name": cluster_name, "members": list(range(len(notes)))}
    if profile_name is not None:
        cluster["profile_name"] = profile_name
    cm._save_clusters_checkpoint(v, "book", notes, [cluster], cm.CLUSTERS_FROM_LLM)

    cm.write_final_character_note(v, "book", {
        "name": page_name, "aliases": [], "age": "unknown", "sex": "female",
        "voice_description": "an old woman", "character_arc": "arc",
    }, notes)
    return v, notes, cluster


# -- the lookup -------------------------------------------------------------

def test_a_renamed_page_is_found_by_content_with_no_migration():
    """The retroactive path: checkpoints already on disk carry no profile_name,
    so the link has to be recoverable from the member_notes_hash alone."""
    v, notes, cluster = vault_with("Xiao", "Madame Xiao")
    d = v / "book" / "Characters"
    found = cm._find_cluster_note(d, cluster, "Xiao", notes, cm._notes_by_member_hash(d))
    assert found is not None and found.name == "Madame Xiao.md", found


def test_a_recorded_profile_name_is_used_directly():
    v, notes, cluster = vault_with("Xiao", "Madame Xiao", profile_name="Madame Xiao")
    d = v / "book" / "Characters"
    found = cm._find_cluster_note(d, cluster, "Xiao", notes, by_hash=None)
    assert found is not None and found.name == "Madame Xiao.md", found


def test_the_curly_apostrophe_class():
    """The mechanism in miniature: the model normalises ’ to ', so the two
    names differ by one character and the lookup misses."""
    v, notes, cluster = vault_with("Cai’Amanth a-Ull", "Cai'Amanth a-Ull")
    d = v / "book" / "Characters"
    found = cm._find_cluster_note(d, cluster, "Cai’Amanth a-Ull", notes,
                                  cm._notes_by_member_hash(d))
    assert found is not None and found.name == "Cai'Amanth a-Ull.md", found


def test_a_cluster_with_no_page_is_still_not_found():
    """The fix must not make everything look done. A genuinely unconsolidated
    cluster has to stay pending."""
    v, notes, cluster = vault_with("Xiao", "Madame Xiao")
    d = v / "book" / "Characters"
    other = {"canonical_name": "Ghost", "members": []}
    assert cm._find_cluster_note(d, other, "Ghost", [], cm._notes_by_member_hash(d)) is None


def test_a_page_belonging_to_a_different_cluster_is_not_claimed():
    """Matching on content means a DIFFERENT cluster's page must not match --
    otherwise the fix would hand one page to two clusters."""
    v, notes, cluster = vault_with("Xiao", "Madame Xiao")
    d = v / "book" / "Characters"
    stranger = [{"chapter": "Book 1 9", "character": "Someone Else",
                 "aliases": [], "age": "unknown", "sex": "male",
                 "voice_description": "x", "content": "different"}]
    assert cm._find_cluster_note(d, {"canonical_name": "Nobody"}, "Nobody", stranger,
                                 cm._notes_by_member_hash(d)) is None


# -- what the user sees -----------------------------------------------------

def test_status_reports_a_renamed_character_as_done_not_pending():
    """The 57/61-forever symptom."""
    v, notes, cluster = vault_with("Xiao", "Madame Xiao")
    status = cm.phase_b_status(v, "book")
    assert status["b1"] == "done", status
    assert [c["status"] for c in status["characters"]] == ["done"], status["characters"]


def test_status_names_the_character_the_page_is_filed_under():
    """Where the two differ, the page's name is the one the rest of the app
    uses -- reporting the cluster's would name someone who exists nowhere."""
    v, notes, cluster = vault_with("Xiao", "Madame Xiao")
    status = cm.phase_b_status(v, "book")
    assert [c["character"] for c in status["characters"]] == ["Madame Xiao"], status["characters"]


def test_status_still_reports_a_missing_page_as_pending():
    v = Path(tempfile.mkdtemp())
    d = v / "book" / "Chapter Book 1 1"
    d.mkdir(parents=True)
    (d / "Xiao.md").write_text(NOTE.format(name="Xiao"), encoding="utf-8")
    notes = cm.read_character_notes(v, "book")
    cm._save_clusters_checkpoint(v, "book", notes,
                                 [{"canonical_name": "Xiao", "members": [0]}], cm.CLUSTERS_FROM_LLM)
    status = cm.phase_b_status(v, "book")
    assert [c["status"] for c in status["characters"]] == ["pending"], status["characters"]


# -- the expensive consequence ----------------------------------------------

def test_a_rename_does_not_mint_a_second_identity_on_the_next_run():
    """The outcome that costs real money and real audio: re-consolidation of a
    character already consolidated, filed under a second name."""
    v, notes, cluster = vault_with("Xiao", "Madame Xiao")
    characters_dir = v / "book" / "Characters"

    calls = []
    original = cm.consolidate_character
    guard = no_tts_guard()
    cm.consolidate_character = lambda *a, **k: calls.append(1) or {
        "name": "Xiao", "aliases": [], "age": "unknown", "sex": "female",
        "voice_description": "an old woman", "character_arc": "arc"}
    try:
        cm.run_phase_b(v, "book", progress_callback=lambda e: None, skip_existing=True)
    finally:
        cm.consolidate_character = original
        cm.resource_monitor.ensure_tts_not_loaded = guard

    pages = sorted(p.name for p in characters_dir.glob("*.md"))
    assert pages == ["Madame Xiao.md"], pages
    assert calls == [], "the character was re-consolidated despite an existing valid page"


def test_the_link_is_recorded_so_the_next_lookup_is_exact():
    """Once a run has resolved a cluster to its page the slow way, it pins the
    link -- so the content scan is a recovery path, not a permanent cost."""
    v, notes, cluster = vault_with("Xiao", "Madame Xiao")
    original = cm.consolidate_character
    guard = no_tts_guard()
    cm.consolidate_character = lambda *a, **k: None
    try:
        cm.run_phase_b(v, "book", progress_callback=lambda e: None, skip_existing=True)
    finally:
        cm.consolidate_character = original
        cm.resource_monitor.ensure_tts_not_loaded = guard
    saved = json.loads((v / "book" / ".clusters.json").read_text(encoding="utf-8"))
    assert saved["clusters"][0].get("profile_name") == "Madame Xiao", saved["clusters"]


def test_a_fallback_page_is_consolidated_again_by_the_next_run():
    """B2's fallback page used to be stamped like a real consolidation, so it
    was kept for good. Found live: a force-stop of the LLM during B2 left two
    mechanical pages (Claudia, Renatus) that every later run reused."""
    v, notes, cluster = vault_with("Xiao", "Xiao")
    page = v / "book" / "Characters" / "Xiao.md"
    page.unlink()
    guard = no_tts_guard()
    original = cm.consolidate_character
    calls = []
    try:
        cm.consolidate_character = lambda *a, **k: None          # the model never answered
        cm.run_phase_b(v, "book", progress_callback=lambda e: None, skip_existing=True)
        text = page.read_text(encoding="utf-8")
        assert cm.FALLBACK_MARK in text and "member_notes_hash: null" in text, text
        cm.restamp_note_hashes(v, "book")
        assert "member_notes_hash: null" in page.read_text(encoding="utf-8"), "a fallback page was stamped done"

        cm.consolidate_character = lambda *a, **k: calls.append(1) or {
            "name": "Xiao", "aliases": [], "age": "unknown", "sex": "female",
            "voice_description": "an old woman", "character_arc": "a real arc"}
        cm.run_phase_b(v, "book", progress_callback=lambda e: None, skip_existing=True)
    finally:
        cm.consolidate_character = original
        cm.resource_monitor.ensure_tts_not_loaded = guard
    assert calls == [1], "the fallback page was reused instead of consolidated"
    text = page.read_text(encoding="utf-8")
    assert cm.FALLBACK_MARK not in text and "a real arc" in text, text


def test_consolidation_runs_in_parallel_and_keeps_the_clusters_order():
    """B2 ran one call at a time (written for a single 256k slot); on a full
    book over three cards that was 41 consolidations back to back on one card.
    In parallel, characters.json must still list the clusters in order, and
    each cluster must record the page it produced -- recorded by the caller,
    since a worker thread setting it raced the checkpoint being serialized."""
    import threading
    import time as _time
    v = Path(tempfile.mkdtemp())
    names = ["Anna", "Boris", "Clara", "Dmitri", "Elena", "Fyodor"]
    d = v / "book" / "Chapter Book 1 1"
    d.mkdir(parents=True)
    for name in names:
        (d / f"{name}.md").write_text(NOTE.format(name=name), encoding="utf-8")
    notes = cm.read_character_notes(v, "book")
    order = {n["character"]: i for i, n in enumerate(notes)}
    clusters = [{"canonical_name": name, "members": [order[name]]} for name in names]
    cm._save_clusters_checkpoint(v, "book", notes, clusters, cm.CLUSTERS_FROM_LLM)

    lock, running, peak = threading.Lock(), [0], [0]
    def consolidate(member_notes, *a, **k):
        name = member_notes[0]["character"]
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        _time.sleep(0.05 * (len(names) - names.index(name)))      # the first finishes last
        with lock:
            running[0] -= 1
        return {"name": f"{name} the Elder", "aliases": [], "age": "unknown", "sex": "female",
                "voice_description": "an old woman", "character_arc": "arc"}

    original = cm.consolidate_character
    guard = no_tts_guard()
    cm.consolidate_character = consolidate
    try:
        cm.run_phase_b(v, "book", progress_callback=lambda e: None, skip_existing=True)
    finally:
        cm.consolidate_character = original
        cm.resource_monitor.ensure_tts_not_loaded = guard
    assert peak[0] == 4, f"{peak[0]} at once, the pool serves 4"
    cast = json.loads((v / "book" / "characters.json").read_text(encoding="utf-8"))
    assert [c["name"] for c in cast] == [f"{n} the Elder" for n in names], [c["name"] for c in cast]
    saved = json.loads((v / "book" / ".clusters.json").read_text(encoding="utf-8"))
    assert [c.get("profile_name") for c in saved["clusters"]] == [f"{n} the Elder" for n in names], saved["clusters"]


def _two_ronalds():
    """Phase B's result for a book whose lead was clustered as two people."""
    v = Path(tempfile.mkdtemp())
    for label, name in (("Book 1 1", "Ronald"), ("Book 1 2", "Ronald Mac Donald")):
        d = v / "book" / f"Chapter {label}"
        d.mkdir(parents=True)
        (d / f"{name}.md").write_text(NOTE.format(name=name), encoding="utf-8")
    notes = cm.read_character_notes(v, "book")
    index = {n["character"]: i for i, n in enumerate(notes)}
    clusters = [{"canonical_name": n, "members": [index[n]], "profile_name": n} for n in ("Ronald", "Ronald Mac Donald")]
    cm._save_clusters_checkpoint(v, "book", notes, clusters, cm.CLUSTERS_FROM_LLM)
    for n in ("Ronald", "Ronald Mac Donald"):
        cm.write_final_character_note(v, "book", {"name": n, "aliases": [], "age": "unknown", "sex": "male",
                                                  "voice_description": "x", "character_arc": "arc"},
                                      [notes[index[n]]])
    return v


def _rerun_b(v):
    original, guard = cm.consolidate_character, no_tts_guard()
    cm.consolidate_character = lambda notes, *a, **k: {"name": notes[0]["character"], "aliases": [], "age": "unknown",
                                                         "sex": "male", "voice_description": "x", "character_arc": "arc"}
    try:
        cm.run_phase_b(v, "book", progress_callback=lambda e: None, skip_existing=True)
    finally:
        cm.consolidate_character = original
        cm.resource_monitor.ensure_tts_not_loaded = guard
    return [c["name"] for c in json.loads((v / "book" / "characters.json").read_text(encoding="utf-8"))]


def test_a_merge_that_only_rewrites_the_cast_comes_back_on_the_next_extraction():
    """Why fold_into exists (seen 2026-10-09: "Ronald" left beside "Ronald Donald Mac")."""
    v = _two_ronalds()
    (v / "book" / "characters.json").write_text(json.dumps([{"name": "Ronald Donald Mac"}]))
    assert cm.orphan_pages(v, "book") == ["Ronald", "Ronald Mac Donald"]
    assert sorted(_rerun_b(v)) == ["Ronald", "Ronald Donald Mac", "Ronald Mac Donald"], \
        "the merge is undone: both merged-away people come back beside the merged one"


def test_a_folded_merge_stays_merged():
    v = _two_ronalds()
    (v / "book" / "characters.json").write_text(json.dumps([{"name": "Ronald Donald Mac", "aliases": ["Ronald", "Ronald Mac Donald"]}]))
    result = cm.fold_into(v, "book", "Ronald Donald Mac", ["Ronald", "Ronald Mac Donald"])
    assert result == {"clusters_folded": 2, "pages_set_aside": ["Ronald", "Ronald Mac Donald"]}, result
    assert cm.orphan_pages(v, "book") == [], "nothing left for the warning"
    assert sorted(p.name for p in (v / "book" / "Characters" / cm.MERGED_PAGES).glob("*.md")) == \
        ["Ronald Mac Donald.md", "Ronald.md"], "set aside, never deleted"
    saved = json.loads((v / "book" / ".clusters.json").read_text())["clusters"]
    assert len(saved) == 1 and saved[0]["profile_name"] == "Ronald Donald Mac" and len(saved[0]["members"]) == 2
    assert _rerun_b(v) == ["Ronald Donald Mac"], "one person, under the name the merge chose"


def test_a_checkpoint_survives_the_book_moving():
    """The Phase B1 checkpoint used to hash each note's ABSOLUTE path, so any
    move invalidated it -- relocating a project, restoring an archive to a
    different directory, changing the projects root. Found live: moving one
    book's notes one level down discarded 61 consolidated characters, all of
    them still perfectly valid.

    The hash covers a note's identity WITHIN its book instead, so the same
    notes hash the same wherever the book sits."""
    import shutil
    import tempfile
    from pathlib import Path as _P

    def notes_under(root):
        """Two notes, described exactly as read_character_notes describes them."""
        return [{"note_path": _P(root) / "Chapter 1" / "Jax.md", "character": "Jax",
                 "chapter": "1", "aliases": ["Jack"], "age": 30, "sex": "male",
                 "voice_description": "gravelly", "evolving_traits": "wry"},
                {"note_path": _P(root) / "Chapter 2" / "Xiao.md", "character": "Xiao",
                 "chapter": "2", "aliases": [], "age": 50, "sex": "female",
                 "voice_description": "clipped", "evolving_traits": "stern"}]

    here = _P(tempfile.mkdtemp()) / "Project" / "A Book"
    moved = _P(tempfile.mkdtemp()) / "Somewhere Else" / "A Book"
    assert cm._hash_notes(notes_under(here)) == \
        cm._hash_notes(notes_under(moved)), \
        "the same notes hashed differently just because the book moved"

    # ...and it is still a CONTENT hash: an edited note must invalidate it.
    edited = notes_under(here)
    edited[0]["voice_description"] = "smooth"
    assert cm._hash_notes(edited) != \
        cm._hash_notes(notes_under(here))
    # ...as must a note arriving or leaving.
    assert cm._hash_notes(notes_under(here)[:1]) != \
        cm._hash_notes(notes_under(here))


def test_a_note_identity_is_its_place_in_the_book():
    from pathlib import Path as _P
    note = {"note_path": _P("/anywhere/at/all/Project/A Book/Chapter Book 1 3/Jack Sanguis.md")}
    assert cm._note_identity(note) == "Chapter Book 1 3/Jack Sanguis.md"


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)
