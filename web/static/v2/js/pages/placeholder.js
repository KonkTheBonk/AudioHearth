// A step that has not moved to v2 yet: say so, show where it stands, and
// link to the classic UI, which works on the same project.

import { esc } from "../core.js";
import { summary } from "../shell.js";

const LEDES = {
  import: "Bring the book in, split it into chapters, and choose which ones to narrate.",
  text: "Find the cast, write the script, and get it ready for narration.",
  voices: "Give every main character a voice of their own; the rest share archetype voices.",
  packs: "Convert the shared emotion pool onto each main character's voice with seed-vc.",
  booth: "Render every script line in its speaker's voice and assemble each chapter.",
  export: "Set the pacing, check the audio, and package each book.",
};

export function render(container, { step }) {
  const s = summary.steps[step.id] || {};
  container.innerHTML = `
    <div class="page-head"><div><div class="kicker">Step ${step.n}</div><h1>${step.title}</h1>
      <p class="lede">${LEDES[step.id]}</p></div></div>
    <div class="card placeholder">
      <span class="tag accent">Not in the new UI yet</span>
      <p>Where it stands: <b>${esc(s.sub || "--")}</b>.</p>
      <p>This step still lives in the classic UI. It works on the same project, so anything done there shows up here.</p>
      <a class="btn primary" href="/v2" target="_blank" rel="noopener">Open the classic UI</a>
    </div>`;
}
