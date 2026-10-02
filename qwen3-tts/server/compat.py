"""Compatibility shims for running the vendored qwen_tts against transformers 5.x.

Inert at the pinned transformers 4.57.3 -- every shim here is guarded and fires
only if the pin is raised. Kept rather than deleted because it documents a real
hazard: 5.x breaks this package in more than one place, and the first failure
(a bare KeyError deep in model construction) is not self-explanatory.

Imported for its side effects, before anything touches qwen_tts. Separate from
the package so `server/qwen_tts/` stays a byte-for-byte copy of Alibaba's code
and can be re-synced from upstream without re-applying patches by hand.

Note this shim alone is *not* enough to run on 5.x -- create_causal_mask's
`input_embeds` argument was also renamed there. See requirements.txt.
"""

import torch
from transformers.modeling_rope_utils import ROPE_INIT_FUNCTIONS


def _compute_default_rope_parameters(config, device=None, seq_len=None, **kwargs):
    """Standard (unscaled) RoPE inverse frequencies.

    transformers 4.x exposed this as ROPE_INIT_FUNCTIONS["default"]. In 5.x the
    key was dropped and each model got its own `compute_default_rope_parameters`
    static method instead, with ROPE_INIT_FUNCTIONS reduced to the *scaled* rope
    variants (linear, dynamic, yarn, longrope, llama3, proportional).

    qwen_tts still does a direct `ROPE_INIT_FUNCTIONS[self.rope_type]` lookup,
    and every Qwen3-TTS config declares `rope_type: "default"` -- so on 5.x that
    lookup raises KeyError before a single weight is read. Restoring the key is
    a smaller and more honest fix than editing the vendored model code.

    The body matches both the 4.x function and the 5.x method it replaced. The
    rope_theta lookup accepts either spelling: qwen_tts's own config classes
    carry it as a plain attribute, while 5.x-standardized configs nest it under
    rope_parameters.
    """
    base = getattr(config, "rope_theta", None)
    if base is None:
        base = config.rope_parameters["rope_theta"]

    dim = getattr(config, "head_dim", None) or config.hidden_size // config.num_attention_heads

    inv_freq = 1.0 / (
        base ** (torch.arange(0, dim, 2, dtype=torch.int64).to(device=device, dtype=torch.float) / dim)
    )
    # Second element is the attention scaling factor, unused for unscaled RoPE.
    return inv_freq, 1.0


def apply() -> None:
    if "default" not in ROPE_INIT_FUNCTIONS:
        ROPE_INIT_FUNCTIONS["default"] = _compute_default_rope_parameters
        print("[compat] registered ROPE_INIT_FUNCTIONS['default'] for transformers 5.x", flush=True)
