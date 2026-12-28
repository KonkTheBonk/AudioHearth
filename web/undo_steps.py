"""Which requests are steps the user can undo, and what each is called.

Every route that can change something is in exactly one of the two tables;
tests/test_undo_routes.py fails when a new one is in neither. An endpoint that
knows more says it better with undo.name_step("Merge The Ogre into Haylee").

A job belongs to the request that started it: the whole job is one step,
cancelled and failed ones included (server._start_job).
"""
from starlette.concurrency import run_in_threadpool

import projects
import undo

STEPS = {
    ("PATCH", "/api/projects/settings"): "Change the book's settings",
    ("PATCH", "/api/pacing"): "Change the pauses",
    ("PATCH", "/api/export/metadata"): "Change the export details",
    ("POST", "/api/export/cover"): "Change the cover",
    ("POST", "/api/hygiene/apply"): "Remove repeated lines from the text",
    ("POST", "/api/volumes/{volume}/detect-chapters"): "Detect a volume's chapters",
    ("DELETE", "/api/volumes/{volume}"): "Remove a volume",
    ("POST", "/api/volumes/{volume}/replace"): "Replace a volume",
    ("POST", "/api/ingest"): "Import a book",
    ("POST", "/api/ingest/url"): "Import a book from a link",
    ("POST", "/api/ingest/append"): "Append a volume",
    ("POST", "/api/crawl/apply"): "Append new chapters",
    ("POST", "/api/crawl/chapter/{index}/refresh"): "Fetch a chapter again",
    ("POST", "/api/chapters/skip"): "Change the skipped chapters",
    ("POST", "/api/chapters/detect"): "Detect chapters",
    ("POST", "/api/characters/extract"): "Extract characters",
    ("POST", "/api/characters/enrich"): "Enrich voice profiles",
    ("POST", "/api/characters/reset"): "Reset the characters",
    ("POST", "/api/characters/merge"): "Merge characters",
    ("POST", "/api/characters/fold-page"): "Merge a leftover page",
    ("POST", "/api/characters/voice-transfer/retry"): "Copy a merged voice",
    ("POST", "/api/characters/assign-speaker"): "Assign a speaker",
    ("POST", "/api/characters/proposals/{proposal_id}/dismiss"): "Dismiss a cast suggestion",
    ("POST", "/api/characters/proposals/{proposal_id}/apply"): "Apply a cast suggestion",
    ("PATCH", "/api/characters/{index}"): "Edit a character",
    ("POST", "/api/characters/{index}/suggest"): "Suggest a character's profile",
    ("POST", "/api/characters/classify-cast"): "Choose main and supporting cast",
    ("POST", "/api/characters/discard-unused-voices"): "Discard unused voices",
    ("POST", "/api/narrator/toggle"): "Treat the Narrator as a character",
    ("POST", "/api/narrator/analyse"): "Analyse the narrator",
    ("POST", "/api/narrator/directions"): "Redo the narrator's directions",
    ("POST", "/api/voices/neutral/generate"): "Generate a voice",
    ("POST", "/api/voices/neutral/upload"): "Upload a voice",
    ("POST", "/api/voices/neutral/generate-all"): "Generate all voices",
    ("POST", "/api/voices/gain"): "Change a voice's volume",
    ("POST", "/api/voices/packs/import"): "Import a voice",
    ("POST", "/api/voices/archetypes/import-pool"): "Import supporting voices",
    ("POST", "/api/voices/archetypes/generate"): "Generate a supporting voice",
    ("POST", "/api/voices/archetypes/generate-all"): "Generate all supporting voices",
    ("POST", "/api/voices/pool/generate"): "Generate an emotion reference",
    ("POST", "/api/voices/pool/generate-all"): "Generate all emotion references",
    ("POST", "/api/emotion-pack/generate"): "Generate an emotion pack",
    ("POST", "/api/emotion-pack/generate-clip"): "Generate an emotion clip",
    ("POST", "/api/emotion-pack/generate-all"): "Generate all emotion packs",
    ("POST", "/api/chunking/run"): "Write scripts",
    ("POST", "/api/chunking/reset"): "Reset the scripts",
    ("POST", "/api/chunking/reset-chapter"): "Reset a chapter's script",
    ("POST", "/api/narration/accept-chapter"): "Mark a chapter finished",
    ("POST", "/api/narration/resolve-orphan-speakers"): "Give unplaced names a stand-in voice",
    ("POST", "/api/speakers/resolve"): "Propose identities",
    ("POST", "/api/speakers/apply"): "Apply proposed identities",
    ("POST", "/api/breeze/extend-scripts"): "Add directions to the scripts",
    ("POST", "/api/breeze/vocal-events"): "Add vocal events",
    ("POST", "/api/breeze/vocal-events/remove"): "Remove all vocal events",
    ("POST", "/api/breeze/vocal-events/density"): "Change how many vocal events",
    ("POST", "/api/enhancements"): "Add a rewrite",
    ("POST", "/api/enhancements/import"): "Import rewrites",
    ("PATCH", "/api/enhancements/{prompt_id}"): "Edit a rewrite",
    ("DELETE", "/api/enhancements/{prompt_id}"): "Delete a rewrite",
    ("POST", "/api/enhancements/run"): "Run the rewrites",
    ("POST", "/api/enhancements/accept"): "Accept the rewrites",
    ("POST", "/api/enhancements/reject"): "Reject the rewrites",
    ("POST", "/api/enhancements/discard-all"): "Discard all rewrites",
}

_MACHINE = "this computer's setup, not the book"
_RUNNING = "starts or stops something; no book file changes"
_AUDIO = "rendered audio only: made again from text and voices, too large to keep twice"
_READS = "looks, changes nothing in the book"
_PROJECT = "a whole project or how it is stored, not a change within a book"

NOT_STEPS = {
    ("PATCH", "/api/config"): _MACHINE,
    ("PATCH", "/api/endpoints/{service}"): _MACHINE,
    ("POST", "/api/endpoints/{service}/test"): _READS,
    ("POST", "/api/workers"): _MACHINE,
    ("POST", "/api/workers/remove"): _MACHINE,
    ("POST", "/api/topology/test"): _READS,
    ("POST", "/api/llm/setup"): _MACHINE,
    ("POST", "/api/llm/setup/reset"): _MACHINE,
    ("POST", "/api/audio/setup/{kind}"): _MACHINE,
    ("POST", "/api/audio/setup/{kind}/reset"): _MACHINE,
    ("POST", "/api/audio-backend"): "which engine's voices and audio are used; switching back is the undo",
    ("POST", "/api/model-servers/stop"): _RUNNING,
    ("POST", "/api/llm/force-stop"): _RUNNING,
    ("POST", "/api/llm/start"): _RUNNING,
    ("POST", "/api/tts/force-stop"): _RUNNING,
    ("POST", "/api/tts/start"): _RUNNING,
    ("POST", "/api/emergency-stop"): _RUNNING,
    ("POST", "/api/jobs/{job_id}/cancel"): _RUNNING,
    ("POST", "/api/projects"): _PROJECT,
    ("POST", "/api/projects/load"): _PROJECT,
    ("POST", "/api/projects/migrate"): _PROJECT,
    ("POST", "/api/projects/relocate-notes"): _PROJECT,
    ("POST", "/api/projects/archive"): _PROJECT,
    ("POST", "/api/projects/restore"): _PROJECT,
    ("POST", "/api/projects/delete"): _PROJECT,
    ("POST", "/api/narration/generate"): _AUDIO,
    ("POST", "/api/narration/generate-all"): _AUDIO,
    ("POST", "/api/narration/generate-chapters"): _AUDIO,
    ("POST", "/api/narration/reassemble"): _AUDIO,
    ("POST", "/api/narration/repair-endings"): _AUDIO,
    ("POST", "/api/narration/noise-check"): _AUDIO,
    ("POST", "/api/narration/denoise"): _AUDIO,
    ("POST", "/api/narration/denoise/restore"): _AUDIO,
    ("POST", "/api/narration/qc-pass"): _AUDIO,
    ("POST", "/api/audio/leftovers/remove"): _AUDIO,
    ("POST", "/api/export/volume"): "makes a file from the book",
    ("POST", "/api/export/chapters"): "makes files from the book",
    ("POST", "/api/crawl/check"): _READS,
    ("POST", "/api/enhancements/check"): _READS,
    ("POST", "/api/voices/neutral/similarity"): _READS,
    ("POST", "/api/emotion-pack/check-consistency"): _READS,
    ("POST", "/api/undo"): "is the undo",
}


def label_for(app, scope) -> str | None:
    """What the step this request makes is called; None when it is no step."""
    if scope["method"] in ("GET", "HEAD", "OPTIONS"):
        return None
    for route in app.routes:
        if route.matches(scope)[0].value == 2:       # Match.FULL
            return STEPS.get((scope["method"], getattr(route, "path", "")))
    return None


async def run(app, request, call_next):
    """The request, recorded as one step when it changes the book."""
    label = label_for(app, request.scope)
    project = projects.active_project() if label else None
    if project is None:
        undo.naming(None)
        return await call_next(request)
    holder = undo.naming(label)
    await run_in_threadpool(undo.before, project)
    try:
        return await call_next(request)
    finally:
        # A job started by it records the step itself, when it ends.
        await run_in_threadpool(undo.after, project, holder["label"], skip=holder.get("job", False),
                                joins=holder.get("joins", False))


def for_job(fn):
    """(`fn` recording its step when it ends, a function to call if it never
    starts). Both do nothing for a job whose request is no step."""
    holder = undo.current()
    project = projects.active_project() if holder else None
    if project is None:
        return fn, lambda: None
    undo.before(project)
    holder["job"] = True

    def run_job(**kwargs):
        try:
            return fn(**kwargs)
        finally:
            undo.after(project, holder["label"])

    def never_started():
        holder["job"] = False
        undo.after(project, holder["label"], skip=True)

    return run_job, never_started
