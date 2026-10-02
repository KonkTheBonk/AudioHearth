"""Does the output follow the SOURCE's intonation, or just wobble?

F0 standard deviation cannot tell expression from instability. These two can:

  CONTOUR r  - Pearson correlation of the output's F0 contour against the
               source's, both in semitones, time-normalised. High = the
               performance's intonation actually transferred.
  JITTER     - median |frame-to-frame F0 change| in semitones. High = rough,
               unstable pitch, which inflates F0 sd without adding meaning.
"""
import sys, os, re
sys.path.insert(0, "/app"); sys.path.insert(0, "/app/vendor")
import safe_torch_load  # noqa
import numpy as np, librosa

def f0_semitones(p):
    w, sr = librosa.load(p, sr=22050)
    f0, v, _ = librosa.pyin(w, fmin=60, fmax=400, sr=sr, frame_length=1024)
    f0 = np.where(v & ~np.isnan(f0), f0, np.nan)
    idx = np.arange(len(f0)); ok = ~np.isnan(f0)
    if ok.sum() < 20:
        return None
    f0 = np.interp(idx, idx[ok], f0[ok])                 # bridge unvoiced gaps
    return 12 * np.log2(f0 / np.median(f0))

def resample_to(a, n):
    return np.interp(np.linspace(0, len(a) - 1, n), np.arange(len(a)), a)

def jitter(s):
    return float(np.median(np.abs(np.diff(s))))

V, O = "/voices", "/output/v1-vs-v2"
emos = sorted(re.search(r'\[(.+?)\]', f).group(1) for f in os.listdir(V)
              if f.startswith("Sir Roger de Toumeville [") and f.endswith("PACK.wav") and "[neutral]" not in f)

print(f"{'emotion':14s} | {'contour r vs source':^19s} | {'jitter (semitones)':^19s}")
print(f"{'':14s} | {'v1':>8s} {'v2':>8s} | {'src':>5s} {'v1':>5s} {'v2':>5s}")
print("-" * 60)
acc = {"r1": [], "r2": [], "js": [], "j1": [], "j2": []}
for emo in emos:
    s = f0_semitones(f"{V}/Sir Roger de Toumeville [{emo}] PACK.wav")
    a = f0_semitones(f"{O}/v1_stp100_{emo}.wav")
    b = f0_semitones(f"{O}/v2_stp100_{emo}.wav")
    if s is None or a is None or b is None:
        print(f"{emo:14s} |  (unvoiced)"); continue
    n = min(len(s), len(a), len(b))
    sr_, ar, br = resample_to(s, n), resample_to(a, n), resample_to(b, n)
    r1 = float(np.corrcoef(sr_, ar)[0, 1]); r2 = float(np.corrcoef(sr_, br)[0, 1])
    js, j1, j2 = jitter(s), jitter(a), jitter(b)
    for k, val in zip(("r1","r2","js","j1","j2"), (r1,r2,js,j1,j2)): acc[k].append(val)
    print(f"{emo:14s} | {r1:8.3f} {r2:8.3f} | {js:5.3f} {j1:5.3f} {j2:5.3f}")
print("-" * 60)
m = {k: np.mean(v) for k, v in acc.items()}
print(f"{'MEAN':14s} | {m['r1']:8.3f} {m['r2']:8.3f} | {m['js']:5.3f} {m['j1']:5.3f} {m['j2']:5.3f}")
print(f"\ncontour correlation: v2 better on {sum(1 for a,b in zip(acc['r1'],acc['r2']) if b>a)}/{len(acc['r1'])} emotions")
print(f"jitter vs source:    v1 {m['j1']/m['js']:.2f}x   v2 {m['j2']/m['js']:.2f}x   (1.0 = same roughness as source)")
