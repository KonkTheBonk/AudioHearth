"""Force torch.load(weights_only=True) process-wide.

seed-vc pins torch 2.4.0, where weights_only still defaults to False -- so every
one of its 29 torch.load() call sites unpickles freely, which is arbitrary code
execution if a checkpoint is ever swapped or mirrored from somewhere untrusted.
The repo passes weights_only nowhere.

Verified against every checkpoint the v1 and v2 inference paths load: all are
pure state_dicts whose only pickle GLOBALs are collections.OrderedDict,
torch.*Storage and torch._utils._rebuild_tensor_v2 -- all core-allowlisted since
weights_only was introduced. So forcing it on costs nothing and closes the hole.

Import this BEFORE any seed-vc module. Patching torch.load rather than editing
call sites means it also covers dependencies, and survives a git pull.
"""
import torch

_original_load = torch.load


def _safe_load(*args, **kwargs):
    kwargs.setdefault("weights_only", True)
    return _original_load(*args, **kwargs)


torch.load = _safe_load
