// Which review controls a rewrite layer shows, from that layer's status in
// GET /api/enhancements. No DOM: tests/test_rewrite_review.py runs it in node.
//
// A finished pass is reviewable even when it edited no line. Its chapters
// count as applied only once accepted (script_enhancement._applied.json), so
// with Accept hidden the next run redid them all; and accepting it can retract
// earlier accepted edits for those chapters, so it is never accepted silently
// either (PR #82 review).
export function reviewState(pending = {}, accepted = {}) {
  const lines = pending.lines || 0;
  const completed = (pending.completed || []).length;
  return {
    reviewable: lines > 0 || completed > 0,          // Accept / Reject shown
    diff: lines ? "pending" : accepted.lines ? "accepted" : null,   // which diff "Review" opens
    blocksRun: lines > 0,                             // running again would discard unreviewed edits
    lines,
    completed,
    retracts: (pending.retracts || []).length,        // accepted chapters an Accept would clear
  };
}
