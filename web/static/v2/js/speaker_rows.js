// What the Speakers tab says about each unplaced name, from GET
// /api/speakers/unresolved (its lines), /api/characters/unresolved-speakers
// (who else is called that) and the last "Propose identities" run. No DOM:
// tests/test_speaker_rows.py runs it in node.
//
// ONE row per name. The suggestions and the unmatched names were two lists that
// did not know about each other: a name being placed in the first still stood
// in the second, a line without an answer was promised a "generic voice" while
// narration skips it, and "split" explained neither (2026-12-28).
export const lineKey = (unit, index) => `${unit}\n${index}`;

export function speakerRows(summary = {}, identity = {}, proposal = null) {
  const answers = new Map(), asked = new Set((proposal?.unresolved || []));
  for (const [unit, index, name, label] of proposal?.resolved_keys || []) {
    answers.set(lineKey(unit, index), { label, name });
    asked.add(label);
  }
  for (const c of proposal?.choices || []) {
    answers.set(lineKey(c.unit, c.index), { label: c.label, options: c.options, why: c.why });
    asked.add(c.label);
  }
  const known = new Map((identity.unresolved || []).map(r => [r.speaker, r]));
  // Rows come from the scripts as they are NOW: a name placed some other way
  // since the run takes its suggestions with it.
  return (summary.labels || []).map(l => {
    const lines = l.lines.map(x => {
      const a = answers.get(lineKey(x.unit, x.index));
      return a && a.label === l.speaker ? { ...x, name: a.name || null, options: a.options || [], why: a.why || "" }
        : { ...x, name: null, options: [], why: "" };
    });
    const tally = new Map();
    for (const x of lines) if (x.name) tally.set(x.name, (tally.get(x.name) || 0) + 1);
    const people = [...tally].map(([name, count]) => ({ name, count })).sort((a, b) => b.count - a.count);
    const undecided = lines.filter(x => !x.name && x.options.length).length;
    const suggested = asked.has(l.speaker);
    // A line torn between two people is only covered by giving the whole name
    // away when the person is one of the two.
    const only = people.length === 1 && lines.every(x => x.name || !x.options.length
      || x.options.some(o => o.name === people[0].name)) ? people[0].name : null;
    return {
      label: l.speaker, generic: !!l.generic, count: lines.length, chapters: l.units.length, lines,
      people, undecided, suggested, unanswered: suggested ? lines.filter(x => !x.name && !x.options.length).length : 0,
      only, contested: known.get(l.speaker)?.contested || [], suggestions: known.get(l.speaker)?.suggestions || [],
    };
  });
}

// The rows a "Save" of the line-by-line list sends: [unit, line, name, label].
// `picks` overrides the suggestion; "" = left unplaced on purpose.
export function lineResolutions(row, picks = new Map()) {
  return row.lines.map(x => [x.unit, x.index, picks.has(lineKey(x.unit, x.index)) ? picks.get(lineKey(x.unit, x.index)) : x.name, row.label])
    .filter(r => r[2]);
}
