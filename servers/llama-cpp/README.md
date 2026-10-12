# llama.cpp legal packaging

The runtime stays at the pinned upstream digest. Build with
`python servers/tools/images.py build llm-cuda llm-rocm` from the repository root.
The shared build step adds /app/Legal with upstream MIT notices, installed-notice
inventory and packaging source. No inference binaries or runtime settings change.
Standalone Containerfile builds are intermediate images; release through images.py
so the legal layer is included and verified before publication.
