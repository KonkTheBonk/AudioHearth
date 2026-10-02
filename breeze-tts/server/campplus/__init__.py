"""CAMPPlus speaker-verification model (3D-Speaker, Apache-2.0 -- see each file's
header), copied from seed-vc/server/vendor/modules/campplus/ on 2026-10-02.

Here for /v1/similarity only: the cast-similarity and identity-drift checks need
a speaker embedding, not voice conversion, so a Breeze project does not need the
seed-vc service at all. Same weights (models/campplus/campplus_cn_common.bin,
sha256 3388cf5f...) and same feature pipeline as seed-vc's SimilarityEncoder,
so scores -- and every threshold calibrated on them -- carry over unchanged.
Only change from the copy: DTDNN.py imports campplus.layers instead of
modules.campplus.layers.
"""
