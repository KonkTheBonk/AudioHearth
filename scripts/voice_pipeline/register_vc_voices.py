"""Register Sir Roger's seed-vc-converted emotion clips as real TTS voices,
so chapter_clone_from_pack.py can clone from them. See seed_VC.md.

Two generations now exist:
- v1 (VOICE_TAG="VC"): ai-tts/output/vc-test/"<character> [<emotion>] VC.wav",
  already in the production naming convention.
- v2 (VOICE_TAG="VC2"): ai-tts/output/v1-vs-v2/"v2i7_stp100_<emotion>.wav" --
  the validated settings from seed_VC.md §9.7 (intelligibility_cfg_rate=0.7,
  100 diffusion steps), which is what "going forward we use v2" refers to.
  Different naming convention (a comparison-run artifact, not yet organized
  into the production layout), mapped explicitly below.
  `neutral` has no v2 conversion on disk -- it's the conversion *target*
  itself, so [neutral] PACK.wav is reused as-is rather than reconverting an
  identity onto itself.

Registration just needs a matching reference transcript per clip.
Conversion doesn't change spoken content, only timbre, so the same text
used to generate the original (pre-conversion) PACK clip is still correct
for its converted counterpart.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import resource_monitor  # noqa: E402
import tts  # noqa: E402
import vault  # noqa: E402

CHARACTER_NAME = "Sir Roger de Toumeville"
VOICES_DIR = vault.env_path("AUDIOBOOK_TTS_VOICES", "/mnt/SteamSSD/ai-tts/voices")
V1_DIR = vault.env_path("AUDIOBOOK_TTS_OUTPUT", "/mnt/SteamSSD/ai-tts/output") / "vc-test"
V2_DIR = vault.env_path("AUDIOBOOK_TTS_OUTPUT", "/mnt/SteamSSD/ai-tts/output") / "v1-vs-v2"
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _register(name: str, wav_path: Path, text: str) -> bool:
    if not wav_path.is_file():
        return False
    if tts.voice_exists(name):
        return None
    tts.register_voice(name=name, audio_path=wav_path, reference_text=text)
    return True


def main():
    resource_monitor.ensure_llm_not_loaded()
    reference_texts = json.loads((PROJECT_ROOT / "emotion_reference_texts.json").read_text(encoding="utf-8"))

    for version, tag, source_dir, filename_fn in (
        ("v1", "VC", V1_DIR, lambda e: f"{CHARACTER_NAME} [{e}] VC.wav"),
        ("v2", "VC2", V2_DIR, lambda e: f"v2i7_stp100_{e}.wav"),
    ):
        print(f"=== {version} ({tag}) ===")
        registered, skipped, missing = 0, 0, []
        for emotion, text in reference_texts.items():
            name = f"{CHARACTER_NAME} [{emotion}] {tag}"
            if version == "v2" and emotion == "neutral":
                wav_path = VOICES_DIR / f"{CHARACTER_NAME} [neutral] PACK.wav"
            else:
                wav_path = source_dir / filename_fn(emotion)
            result = _register(name, wav_path, text)
            if result is None:
                skipped += 1
            elif result:
                registered += 1
                print(f"  registered {name!r} <- {wav_path.name}")
            else:
                missing.append(emotion)
        print(f"  Registered: {registered}, skipped: {skipped}, missing: {missing}")
        print()


if __name__ == "__main__":
    main()
