// The script view's marks on a narrated line. No DOM: tests/test_script_view.py
// runs it in node.

const esc = value => String(value ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));

const tokens = text => (text || "").split(/(\s+)/).filter(t => t !== "");

// For each token of `b`, the index of the token of `a` it was kept from, or
// -1 when it was added (longest common subsequence).
function keptFrom(a, b) {
  const n = a.length, m = b.length;
  const dp = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
  const out = new Array(m).fill(-1);
  for (let i = 0, j = 0; i < n && j < m;) {
    if (a[i] === b[j]) { out[j] = i; i++; j++; } else if (dp[i + 1][j] >= dp[i][j + 1]) i++; else j++;
  }
  return out;
}

// The narrated line with only ADDED words marked: "rw" a rewrite's (added
// against the chunker's line), "ev" a vocal event's (added on top of the
// rewritten text), and a bar at each offset where a new clip starts.
export function narratedHtml(original, rewritten, narrated, cuts = []) {
  const N = tokens(narrated);
  let cls = N.map(() => "");
  if (narrated !== original) {
    const R = tokens(rewritten), fromR = keptFrom(R, N);
    const rFromO = rewritten === original ? R.map((_, k) => k) : keptFrom(tokens(original), R);
    cls = N.map((t, j) => fromR[j] < 0 ? "ev" : rFromO[fromR[j]] < 0 ? "rw" : "");
  }
  // A space takes the mark only between two words of the same mark, so a
  // highlight covers a phrase, never the gap beside it.
  const word = N.map(t => !/^\s+$/.test(t));
  cls = cls.map((c, j) => {
    if (word[j]) return c;
    const prev = cls.slice(0, j).findLast((_, k) => word[k]), next = cls.slice(j + 1).find((_, k) => word[j + 1 + k]);
    return prev && prev === next ? prev : "";
  });
  const at = new Set(cuts);
  let html = "", run = "", runCls = "", pos = 0;
  const flush = () => { if (run) html += runCls ? `<mark class="${runCls}">${run}</mark>` : run; run = ""; };
  N.forEach((t, j) => {
    if (word[j] && at.has(pos)) { flush(); html += `<span class="clip-cut" title="A new clip starts here"></span>`; }
    if (cls[j] !== runCls) { flush(); runCls = cls[j]; }
    run += esc(t);
    pos += t.length;
  });
  flush();
  return html;
}
