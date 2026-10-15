# Contributing

Thank you for your interest in Audiobook Studio. It is a one-person project, built
around specific hardware and reading habits, and that shapes how you can help.

## Issues, not pull requests

**Bug reports and ideas are welcome as [issues](https://github.com/KonkTheBonk/Audiobook-Studio/issues).
Pull requests are not accepted** and will be closed without review.

That is not a judgement on anyone's work. The app drives containers and GPUs on the
user's own machine, so every change has to be reviewed for what it could do, not only
for whether it works. As the only maintainer I cannot review outside code to that
standard, and merging what I cannot review would put users at risk.

If you want to change something, **fork it** (see below). If you think a change belongs
here, describe it in an issue; a short code excerpt in the issue is fine.

## Reporting a bug

Please include:

- the version: the app version from Help → About and the release you last updated to
  (for example 0.4.16), or the commit if you run from source;
- how you installed it (AppImage with the setup wizard, or from source) and your Linux
  distribution;
- your GPUs and which audio backend the project uses (Qwen or Breeze);
- which step you were on, what you expected and what happened;
- the relevant part of the job log, from `<project>/Data/Logs/jobs/`.

**Never post** book text, your uploads, rendered audio of a book you do not have the
right to share, voice recordings of real people, access tokens (the worker token or a
sharing link), passwords or private paths. Trim logs before pasting: they can quote
the book. Security problems go through [the security policy](SECURITY.md), never a
public issue.

## Forks are encouraged

The code is free software under [AGPL-3.0-or-later](LICENSING.md): you may run, study,
change and share it, including commercially. When you distribute a modified version, or
let other people use one over a network, the licence asks you to offer them its source
under the same licence. The app's **Licences and source** page (`/legal`) is where it
does that: change `SOURCE_REPOSITORY` in `web/server.py` to your fork's address.
Third-party components keep their own terms ([ATTRIBUTION.md](ATTRIBUTION.md)); in
particular, anything rendered with the Breeze model is non-commercial
([model terms](Legal/MODEL_TERMS.md)).

Please make it clear that a fork is a fork, so its users know where to report problems.

### Where to start

- [README.md](README.md): installing, running from source, and the tests.
- [PIPELINE.md](PIPELINE.md): how each step works and the invariants it relies on.
- [CLAUDE.md](CLAUDE.md): detailed architecture notes, written for coding agents but
  readable by anyone.
- `AI Prompts/`: every prompt the pipeline sends to the language model, as plain files.

A few rules the code depends on:

- **Tests are standalone scripts.** Run each `tests/test_*.py` directly and trust its
  exit code. Run them in a clean environment: an exported `AUDIOBOOK_STATE_DIR` or
  `AUDIOBOOK_PROJECT` makes them touch that real installation.
- **Keep book data out of version control.** `web/data/` and `local/` are gitignored
  because they hold copyrighted novels and personal material; keep it that way.
- **Fix the generator, not its output.** If the pipeline produced something wrong, a
  hand edit to the generated data hides the bug that caused it.
- **Prompts stay generic.** A prompt tuned for one book or character fails on the next.

## Licence of what you post

Code or text you post in an issue is offered under the project's licence,
AGPL-3.0-or-later, so it can be used here. Only post what you have the right to share
on those terms.
