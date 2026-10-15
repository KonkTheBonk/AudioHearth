# Collected licence text provenance

Collected 11 October 2026 from local evidence at project base commit
`a8fbd05689c76b638d2621afb4395573641f6905`. Copies are byte-for-byte unchanged.
Installed package files are not tracked project files; their package version is
recorded below. Checksums identify the copies, not legal clearance.

| Copy | Source path at collection | Context | SHA-256 |
|---|---|---|---|
| [AGPL-3.0.txt](licenses/AGPL-3.0.txt) | `.venv/lib/python3.14/site-packages/ebooklib-0.20.dist-info/licenses/LICENSE.txt` | EbookLib 0.20 installed distribution; full AGPL text also referenced by the project licence | `57c8ff33c9c0cfc3ef00e650a1cc910d7ee479a8bc509f6c9209a7c2a11399d6` |
| [EbookLib-AUTHORS.txt](licenses/EbookLib-AUTHORS.txt) | `.venv/lib/python3.14/site-packages/ebooklib-0.20.dist-info/licenses/AUTHORS.txt` | EbookLib 0.20 author attribution | `5f39f9f20994d500d1e79598b1fe9b21b5e439566b8508ee9c00021fbd5c675c` |
| [GPL-3.0.txt](licenses/GPL-3.0.txt) | `servers/seed-vc/server/vendor/LICENSE` | Vendored Seed-VC licence; upstream code commit still needs recovery | `8b1ba204bb69a0ade2bfcf65ef294a920f6bb361b317dba43c7ef29d96332b9b` |
| [Apache-2.0.txt](licenses/Apache-2.0.txt) | `servers/breeze-tts/LICENSE` | Breeze inference code licence; code provenance records e2c5ac2f54fe15daa94237a7dbf31e446660a4c9 | `c8858a5a76440bbca484e134cf7df46385d090dd18b2c58e650f939258802e5b` |
| [Inter-OFL.txt](licenses/Inter-OFL.txt) | `web/static/v2/fonts/Inter-OFL.txt` | Bundled Inter font copyright notice and OFL | `3b0a5fca3d17942cde889069889dedbbbd075e9b599968c82a95f4d944e9b345` |
| [JetBrainsMono-OFL.txt](licenses/JetBrainsMono-OFL.txt) | `web/static/v2/fonts/JetBrainsMono-OFL.txt` | Bundled JetBrains Mono font copyright notice and OFL | `403581b69dac5cff4079205e01c6b467e56af449ecbd7247693ddb1baafa005b` |

The repository's root [LICENSE](../LICENSE) is the current FSF text,
fetched 15 October 2026 from https://www.gnu.org/licenses/agpl-3.0.txt
(SHA-256 `0d96a4ff68ad6d4b6f1f30f713b18d5184912ba8dd389f86aa7710db079abcb0`). It differs
from the AGPL-3.0.txt copy above only in three `http` -> `https` URLs.

The AGPL and GPL documents include examples and instructions for applying the
licence. Those examples do not establish this project's copyright holder or grant
permission to change another component's licence version. In particular, a copy
of GPLv3 alone does not establish whether every covered component is v3-only or
v3-or-later. Confirm each component's actual grant.

## Other evidence

Public upstream texts use immutable revision URLs and checksums recorded in
[UPSTREAM_EVIDENCE.json](UPSTREAM_EVIDENCE.json).

The broad installed Python/npm collection has been moved to private, gitignored
audit storage. It is not a public shipping list. Installed package notices should
be retained and indexed in the actual release where applicable, rather than
automatically duplicated here. See [source information](SOURCES.md).
