"""Speaker-identity consistency check using seed-vc's own CAMPPlus encoder.

Answers one question quantitatively: do a character's emotion clips sound like
the same person? Reports cosine similarity in CAMPPlus speaker-embedding space,
which is what a speaker-verification model is actually trained to measure.
"""
import sys, itertools, glob, os
sys.path.insert(0, "/app"); sys.path.insert(0, "/app/vendor")
import safe_torch_load  # noqa
import torch, librosa, numpy as np, torchaudio
from modules.campplus.DTDNN import CAMPPlus
from huggingface_hub import hf_hub_download

dev = "cuda" if torch.cuda.is_available() else "cpu"
m = CAMPPlus(feat_dim=80, embedding_size=192)
m.load_state_dict(torch.load(hf_hub_download("funasr/campplus", "campplus_cn_common.bin"), map_location="cpu"))
m.eval().to(dev)

def emb(path):
    wav, _ = librosa.load(path, sr=16000)
    t = torch.from_numpy(wav).unsqueeze(0).float().to(dev)
    f = torchaudio.compliance.kaldi.fbank(t, num_mel_bins=80, dither=0, sample_frequency=16000)
    f = f - f.mean(dim=0, keepdim=True)
    with torch.no_grad():
        e = m(f.unsqueeze(0))
    return torch.nn.functional.normalize(e.squeeze(0), dim=-1).cpu()

def report(label, paths, anchor=None):
    embs = {os.path.basename(p): emb(p) for p in paths}
    names = list(embs)
    pairs = [float(embs[a] @ embs[b]) for a, b in itertools.combinations(names, 2)]
    print(f"\n=== {label}  (n={len(names)}) ===")
    print(f"  pairwise cosine: mean {np.mean(pairs):.3f}   min {np.min(pairs):.3f}   max {np.max(pairs):.3f}   std {np.std(pairs):.3f}")
    if anchor is not None:
        a = emb(anchor)
        sims = sorted(((float(a @ embs[n]), n) for n in names))
        print(f"  vs neutral anchor: mean {np.mean([s for s,_ in sims]):.3f}   worst {sims[0][0]:.3f} ({sims[0][1][:44]})")
    return np.mean(pairs)

V, O = "/voices", "/output/vc-test"
orig = sorted(os.path.join(V, f) for f in os.listdir(V)
              if f.startswith("Sir Roger de Toumeville [") and f.endswith("PACK.wav"))
conv = sorted(glob.glob(os.path.join(O, "roger_vc_*.wav")))
anchor = os.path.join(V, "Sir Roger de Toumeville.wav")

b = report("BEFORE - VoiceDesign emotion clips", orig, anchor)
a = report("AFTER  - same clips through seed-vc", conv, anchor)
print(f"\nintra-character consistency: {b:.3f} -> {a:.3f}   ({'+' if a>b else ''}{(a-b):.3f})")
