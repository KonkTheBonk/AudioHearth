#!/usr/bin/env python3
"""Write servers/models.lock.json: every model file the servers load, with the
Hugging Face repo, revision, size and checksum it was downloaded as.

    python servers/tools/lock_models.py <models root> [<llm models root>]

Reads what is ON DISK -- the .cache/huggingface/download/*.metadata files that
`hf download --local-dir` leaves, and the refs/ + snapshots/ of a hub cache --
so the lock records what was actually tested, not what a repo holds today.
Checksums: "sha256" for LFS files (the etag IS the sha256), "git_sha1" for small
files stored in git (sha1 of "blob <size>\\0" + content).
"""
import hashlib, json, sys, urllib.request
from pathlib import Path

# What each backend loads, where it goes under the install's models folder, and
# how it is laid out there. Revision and files come from disk.
ENTRIES = [
    {"id": "qwen3-tts-base", "backends": ["qwen"], "repo": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
     "target": "qwen3-tts/Qwen3-TTS-12Hz-1.7B-Base", "layout": "local-dir"},
    {"id": "qwen3-tts-customvoice", "backends": ["qwen"], "repo": "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
     "target": "qwen3-tts/Qwen3-TTS-12Hz-1.7B-CustomVoice", "layout": "local-dir"},
    {"id": "qwen3-tts-voicedesign", "backends": ["qwen"], "repo": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
     "target": "qwen3-tts/Qwen3-TTS-12Hz-1.7B-VoiceDesign", "layout": "local-dir"},
    {"id": "breeze-tts-2", "backends": ["breeze"], "repo": "BreezeBlue/Breeze-TTS-2",
     "target": "breeze-tts", "layout": "local-dir",
     "note": "Weights licence: everything rendered with them is non-commercial."},
    # A flat copy of one file from funasr/campplus (Breeze's speaker similarity).
    {"id": "campplus", "backends": ["breeze"], "repo": "funasr/campplus",
     "target": "campplus", "layout": "flat", "files": ["campplus_cn_common.bin"]},
    {"id": "gemma-4-12b-qat", "backends": ["llm"], "repo": "unsloth/gemma-4-12B-it-qat-GGUF",
     "target": "llm/gemma-4-12B-it-qat-MTP-GGUF", "layout": "local-dir",
     "only": ["gemma-4-12B-it-qat-UD-Q4_K_XL.gguf", "mtp-gemma-4-12B-it.gguf"]},
]
# seed-vc runs with HF_HUB_OFFLINE=1 against a hub cache: every repo it touches.
SEEDVC_HUB = "seed-vc/hf/hub"


def git_sha1(path):
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def checksum_field(etag):
    return {"sha256": etag} if len(etag) == 64 else {"git_sha1": etag}


def repo_info(repo):
    try:
        with urllib.request.urlopen(f"https://huggingface.co/api/models/{repo}", timeout=30) as r:
            d = json.load(r)
        return {"license": (d.get("cardData") or {}).get("license"), "gated": d.get("gated") or False}
    except Exception as e:  # recorded, not fatal: the lock is about the bytes
        return {"license": None, "gated": None, "info_error": str(e)}


def local_dir(entry, root):
    base = root / entry["target"]
    meta_root = base / ".cache/huggingface/download"
    files, revisions = [], set()
    for meta in sorted(meta_root.rglob("*.metadata")):
        rel = meta.relative_to(meta_root).as_posix()[: -len(".metadata")]
        if entry.get("only") and rel not in entry["only"]:
            continue
        f = base / rel
        if not f.is_file():
            continue  # metadata for a file that was later removed
        revision, etag = meta.read_text().split()[:2]
        revisions.add(revision)
        files.append({"path": rel, "size": f.stat().st_size, **checksum_field(etag)})
    assert len(revisions) == 1, (entry["id"], revisions)
    return revisions.pop(), files


def hub_cache(root):
    out = []
    for repo_dir in sorted((root / SEEDVC_HUB).glob("models--*")):
        repo = repo_dir.name[len("models--"):].replace("--", "/")
        revision = (repo_dir / "refs/main").read_text().strip()
        files = []
        for f in sorted((repo_dir / "snapshots" / revision).rglob("*")):
            if f.is_symlink() or f.is_file():
                blob = f.resolve()
                files.append({"path": f.relative_to(repo_dir / "snapshots" / revision).as_posix(),
                              "size": blob.stat().st_size, **checksum_field(blob.name)})
        out.append({"repo": repo, "revision": revision, "files": files, **repo_info(repo)})
    return out


def main():
    root = Path(sys.argv[1])
    llm_root = Path(sys.argv[2]) if len(sys.argv) > 2 else root
    models = []
    for e in ENTRIES:
        e = dict(e)
        if e["layout"] == "flat":
            # Same bytes as the hub cache's copy; take the revision from there.
            cache = root / SEEDVC_HUB / ("models--" + e["repo"].replace("/", "--"))
            revision = (cache / "refs/main").read_text().strip()
            files = [{"path": n, "size": (root / e["target"] / n).stat().st_size,
                      "sha256": sha256(root / e["target"] / n)} for n in e.pop("files")]
            cached = {p.name: p.resolve().name for p in (cache / "snapshots" / revision).rglob("*")}
            for f in files:
                assert cached.get(f["path"]) == f["sha256"], f"{f['path']} differs from {e['repo']}@{revision}"
        else:
            src = llm_root if e["target"].startswith("llm/") else root
            target = e["target"]
            if src is llm_root and llm_root is not root:
                target = e["target"].split("/", 1)[1]
            revision, files = local_dir({**e, "target": target}, src)
        e.pop("only", None)
        models.append({**e, "revision": revision, "files": files, **repo_info(e["repo"])})
    models.append({"id": "seed-vc-hub-cache", "backends": ["seed-vc"], "target": "seed-vc/hf/hub",
                   "layout": "hf-cache", "repos": hub_cache(root)})
    out = Path(__file__).resolve().parent.parent / "models.lock.json"
    out.write_text(json.dumps({"schema": 1, "models": models}, indent=2) + "\n")
    total = sum(f["size"] for m in models for f in m.get("files", []) + [g for r in m.get("repos", []) for g in r["files"]])
    print(f"{out}: {len(models)} entries, {total / 1e9:.1f} GB")


if __name__ == "__main__":
    main()
