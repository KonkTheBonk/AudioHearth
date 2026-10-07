import sys, os, re
sys.path.insert(0, "/app"); sys.path.insert(0, "/app/vendor")
import safe_torch_load  # noqa
import torch, librosa, numpy as np, torchaudio
from modules.campplus.DTDNN import CAMPPlus
from huggingface_hub import hf_hub_download

dev = "cuda" if torch.cuda.is_available() else "cpu"
spk = CAMPPlus(feat_dim=80, embedding_size=192)
spk.load_state_dict(torch.load(hf_hub_download("funasr/campplus", "campplus_cn_common.bin"), map_location="cpu"))
spk.eval().to(dev)

def embed(p):
    w, _ = librosa.load(p, sr=16000)
    t = torch.from_numpy(w).unsqueeze(0).float().to(dev)
    f = torchaudio.compliance.kaldi.fbank(t, num_mel_bins=80, dither=0, sample_frequency=16000)
    f = f - f.mean(dim=0, keepdim=True)
    with torch.no_grad(): e = spk(f.unsqueeze(0))
    return torch.nn.functional.normalize(e.squeeze(0), dim=-1).cpu()

def expr(p):
    w, sr = librosa.load(p, sr=22050)
    f0, v, _ = librosa.pyin(w, fmin=60, fmax=400, sr=sr, frame_length=1024)
    fv = f0[v & ~np.isnan(f0)]
    s = 12*np.log2(fv/np.median(fv)) if len(fv) > 10 else np.array([0.0])
    r = librosa.feature.rms(y=w)[0]; r = r[r > r.max()*0.02]; db = 20*np.log10(r/r.max())
    return float(np.std(s)), float(np.percentile(db,95)-np.percentile(db,5))

V, O = "/voices", "/output/v1-vs-v2"
TGT = f"{V}/Sir Roger de Toumeville [neutral] PACK.wav"
e_tgt = embed(TGT)
emos = sorted(re.search(r'\[(.+?)\]', f).group(1) for f in os.listdir(V)
              if f.startswith("Sir Roger de Toumeville [") and f.endswith("PACK.wav") and "[neutral]" not in f)

print(f"{'emotion':14s} | {'SOURCE':^16s} | {'v1 @100':^16s} | {'v2 @100':^16s}")
print(f"{'':14s} | {'sim':>6s} {'F0sd':>5s} {'dyn':>3s} | {'sim':>6s} {'F0sd':>5s} {'dyn':>3s} | {'sim':>6s} {'F0sd':>5s} {'dyn':>3s}")
print("-"*72)
agg = {"src": [], "v1": [], "v2": []}
for emo in emos:
    row = [f"{emo:14s}"]
    for key, p in (("src", f"{V}/Sir Roger de Toumeville [{emo}] PACK.wav"),
                   ("v1", f"{O}/v1_stp100_{emo}.wav"), ("v2", f"{O}/v2_stp100_{emo}.wav")):
        if not os.path.exists(p): row.append(" " * 16); continue
        sim = float(embed(p) @ e_tgt); f0sd, dyn = expr(p)
        agg[key].append((sim, f0sd, dyn))
        row.append(f"{sim:6.3f} {f0sd:5.2f} {dyn:4.1f}")
    print(" | ".join(row))
print("-"*72)
row = [f"{'MEAN':14s}"]
for k in ("src", "v1", "v2"):
    a = np.array(agg[k]); row.append(f"{a[:,0].mean():6.3f} {a[:,1].mean():5.2f} {a[:,2].mean():4.1f}")
print(" | ".join(row))
