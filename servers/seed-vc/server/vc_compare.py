"""Two-axis comparison of voice-conversion outputs.

Identity similarity alone cannot tell you whether a conversion is any good: an
output that has fully adopted the target's timbre may also have flattened the
performance. So this reports both.

  IDENTITY  - CAMPPlus cosine to the target (did the voice transfer?)
              and to the source (how much of the original speaker remains?)
  EXPRESSION- F0 variation in semitones and RMS dynamic range (is it still acted,
              or has it gone flat?)
"""
import sys, os
sys.path.insert(0, "/app"); sys.path.insert(0, "/app/vendor")
import safe_torch_load  # noqa
import torch, librosa, numpy as np, torchaudio
from modules.campplus.DTDNN import CAMPPlus
from huggingface_hub import hf_hub_download

dev = "cuda" if torch.cuda.is_available() else "cpu"
spk = CAMPPlus(feat_dim=80, embedding_size=192)
spk.load_state_dict(torch.load(hf_hub_download("funasr/campplus", "campplus_cn_common.bin"), map_location="cpu"))
spk.eval().to(dev)


def embed(path):
    wav, _ = librosa.load(path, sr=16000)
    t = torch.from_numpy(wav).unsqueeze(0).float().to(dev)
    f = torchaudio.compliance.kaldi.fbank(t, num_mel_bins=80, dither=0, sample_frequency=16000)
    f = f - f.mean(dim=0, keepdim=True)
    with torch.no_grad():
        e = spk(f.unsqueeze(0))
    return torch.nn.functional.normalize(e.squeeze(0), dim=-1).cpu()


def expression(path):
    """F0 spread in semitones + RMS dynamic range in dB -- proxies for 'acted vs flat'."""
    wav, sr = librosa.load(path, sr=22050)
    f0, voiced, _ = librosa.pyin(wav, fmin=60, fmax=400, sr=sr, frame_length=1024)
    f0v = f0[voiced & ~np.isnan(f0)]
    semis = 12 * np.log2(f0v / np.median(f0v)) if len(f0v) > 10 else np.array([0.0])
    rms = librosa.feature.rms(y=wav)[0]
    rms = rms[rms > rms.max() * 0.02]           # ignore silence
    db = 20 * np.log10(rms / rms.max())
    return float(np.std(semis)), float(np.percentile(db, 95) - np.percentile(db, 5))


V = "/voices"
O = "/output/vc-test"
SRC = f"{V}/Sir Roger de Toumeville [furious] PACK.wav"
TGT = f"{V}/Sir Roger de Toumeville [neutral] PACK.wav"

e_src, e_tgt = embed(SRC), embed(TGT)
print(f"source (furious)  <-> target (neutral) baseline cosine: {float(e_src @ e_tgt):.3f}\n")

rows = [("SOURCE  furious PACK", SRC), ("TARGET  neutral PACK", TGT)]
rows += [(f"v2 {n}", f"{O}/srt_vc_v2_{n}.wav") for n in
         ("stp100_noEmo", "stp200_noEmo", "stp100_Emo", "stp200_Emo")]
rows += [("v1 25steps (earlier)", f"{O}/Sir Roger de Toumeville [furious] VC.wav")]

print(f"{'clip':24s} {'->target':>9s} {'->source':>9s} {'F0 sd(st)':>10s} {'dyn(dB)':>8s}")
print("-" * 66)
for label, p in rows:
    if not os.path.exists(p):
        print(f"{label:24s}  (missing)"); continue
    e = embed(p)
    f0sd, dyn = expression(p)
    print(f"{label:24s} {float(e@e_tgt):9.3f} {float(e@e_src):9.3f} {f0sd:10.2f} {dyn:8.1f}")
