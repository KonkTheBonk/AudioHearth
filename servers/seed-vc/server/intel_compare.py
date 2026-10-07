"""Does intelligibility_cfg_rate actually fix v2's mispronunciation, and at what cost?

Adds the metric that directly measures the thing being tuned: word error rate
from Whisper ASR against each clip's known reference transcript. Everything else
(identity, pitch spread, contour fidelity) is carried over so we can see whether
buying intelligibility costs expression.
"""
import sys, os, re, string
sys.path.insert(0, "/app"); sys.path.insert(0, "/app/vendor")
import safe_torch_load  # noqa
import torch, librosa, numpy as np, torchaudio
from modules.campplus.DTDNN import CAMPPlus
from huggingface_hub import hf_hub_download
from transformers import WhisperForConditionalGeneration, WhisperProcessor

dev = "cuda" if torch.cuda.is_available() else "cpu"

spk = CAMPPlus(feat_dim=80, embedding_size=192)
spk.load_state_dict(torch.load(hf_hub_download("funasr/campplus", "campplus_cn_common.bin"), map_location="cpu"))
spk.eval().to(dev)

proc = WhisperProcessor.from_pretrained("openai/whisper-small")
asr = WhisperForConditionalGeneration.from_pretrained("openai/whisper-small").eval().to(dev)

def embed(p):
    w, _ = librosa.load(p, sr=16000)
    t = torch.from_numpy(w).unsqueeze(0).float().to(dev)
    f = torchaudio.compliance.kaldi.fbank(t, num_mel_bins=80, dither=0, sample_frequency=16000)
    f = f - f.mean(dim=0, keepdim=True)
    with torch.no_grad(): e = spk(f.unsqueeze(0))
    return torch.nn.functional.normalize(e.squeeze(0), dim=-1).cpu()

def norm(s):
    s = s.lower().translate(str.maketrans("", "", string.punctuation))
    return [w for w in s.replace("—", " ").replace("…", " ").split() if w]

def wer(ref, hyp):
    r, h = norm(ref), norm(hyp)
    d = np.zeros((len(r)+1, len(h)+1), dtype=int)
    d[:, 0] = np.arange(len(r)+1); d[0, :] = np.arange(len(h)+1)
    for i in range(1, len(r)+1):
        for j in range(1, len(h)+1):
            d[i, j] = min(d[i-1, j]+1, d[i, j-1]+1, d[i-1, j-1] + (r[i-1] != h[j-1]))
    return d[len(r), len(h)] / max(len(r), 1)

def transcribe(p):
    w, _ = librosa.load(p, sr=16000)
    feats = proc(w, sampling_rate=16000, return_tensors="pt").input_features.to(dev)
    with torch.no_grad():
        ids = asr.generate(feats, language="en", task="transcribe", max_new_tokens=200)
    return proc.batch_decode(ids, skip_special_tokens=True)[0]

def f0_semi(p):
    w, sr = librosa.load(p, sr=22050)
    f0, v, _ = librosa.pyin(w, fmin=60, fmax=400, sr=sr, frame_length=1024)
    f0 = np.where(v & ~np.isnan(f0), f0, np.nan)
    idx = np.arange(len(f0)); ok = ~np.isnan(f0)
    if ok.sum() < 20: return None
    return 12*np.log2(np.interp(idx, idx[ok], f0[ok]) / np.median(f0[ok]))

V, O = "/voices", "/output/v1-vs-v2"
TGT = f"{V}/Sir Roger de Toumeville [neutral] PACK.wav"
e_tgt = embed(TGT)
emos = sorted(re.search(r'\[(.+?)\]', f).group(1) for f in os.listdir(V)
              if f.startswith("Sir Roger de Toumeville [") and f.endswith("PACK.wav") and "[neutral]" not in f)

SETS = [("SOURCE", lambda e: f"{V}/Sir Roger de Toumeville [{e}] PACK.wav"),
        ("v1",     lambda e: f"{O}/v1_stp100_{e}.wav"),
        ("v2 i0.0",lambda e: f"{O}/v2_stp100_{e}.wav"),
        ("v2 i0.7",lambda e: f"{O}/v2i7_stp100_{e}.wav")]

acc = {n: {"wer": [], "sim": [], "f0": [], "r": []} for n, _ in SETS}
print(f"{'emotion':13s} " + " ".join(f"|{n:^17s}" for n, _ in SETS))
print(f"{'':13s} " + " ".join(f"|{'WER':>6s}{'sim':>6s}{'F0':>5s}" for _ in SETS))
print("-"*13 + "-"*19*len(SETS))
for emo in emos:
    ref = open(f"{V}/Sir Roger de Toumeville [{emo}] PACK.reference.txt", encoding="utf-8").read().strip()
    src_f0 = f0_semi(f"{V}/Sir Roger de Toumeville [{emo}] PACK.wav")
    cells = []
    for name, fn in SETS:
        p = fn(emo)
        if not os.path.exists(p): cells.append(" "*18); continue
        w_ = wer(ref, transcribe(p)); s_ = float(embed(p) @ e_tgt); f_ = f0_semi(p)
        r_ = np.nan
        if f_ is not None and src_f0 is not None:
            n = min(len(f_), len(src_f0))
            a = np.interp(np.linspace(0,len(src_f0)-1,n), np.arange(len(src_f0)), src_f0)
            b = np.interp(np.linspace(0,len(f_)-1,n), np.arange(len(f_)), f_)
            r_ = float(np.corrcoef(a,b)[0,1])
        acc[name]["wer"].append(w_); acc[name]["sim"].append(s_)
        acc[name]["f0"].append(float(np.std(f_)) if f_ is not None else np.nan)
        acc[name]["r"].append(r_)
        cells.append(f"|{w_*100:5.1f}%{s_:6.3f}{np.std(f_):5.2f}")
    print(f"{emo:13s} " + " ".join(cells))
print("-"*13 + "-"*19*len(SETS))
print(f"{'MEAN':13s} " + " ".join(
    f"|{np.nanmean(acc[n]['wer'])*100:5.1f}%{np.nanmean(acc[n]['sim']):6.3f}{np.nanmean(acc[n]['f0']):5.2f}" for n,_ in SETS))
print(f"{'contour r':13s} " + " ".join(f"|{np.nanmean(acc[n]['r']):17.3f}" for n,_ in SETS))
