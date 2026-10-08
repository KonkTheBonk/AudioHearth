"""Model lifecycle and voice registry for the Qwen3-TTS sidecar.

Two ideas carry most of the weight here:

1. **One model resident at a time.** Requesting a preset that isn't loaded
   unloads whatever is, then loads it -- the same policy as llama.cpp's
   --models-max 1 in ai-stack, for the same reason: a 16GB card can't hold
   several 1.7B TTS models alongside a 12B LLM. Callers never manage this;
   they name a preset (or a model *type*) and the engine sorts it out.

2. **Voice clone prompts are computed once and cached.** Turning a reference
   wav into a clone prompt means running the speech tokenizer and speaker
   encoder over it. Doing that per line would repeat identical work thousands
   of times across a book; doing it per character does it once. The cache is
   dropped whenever the model unloads, since the prompt tensors belong to that
   model instance.
"""

import configparser
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import soundfile as sf
import torch

import compat

# Must run before qwen_tts is imported -- it patches a transformers 5.x
# regression the vendored package trips over. See compat.py.
compat.apply()

from qwen_tts import Qwen3TTSModel  # noqa: E402

DTYPES = {
    "bfloat16": torch.bfloat16,
    "float16": torch.float16,
    "float32": torch.float32,
}


def resolve_dtype(name: str) -> torch.dtype:
    """Map a dtype name to a torch dtype, resolving "auto" against the GPU.

    bf16 needs SM 8.0+ (Ampere and newer). Below that -- and this matters only
    if these files ever move to an older card -- float16 is the safe choice.
    """
    if name in DTYPES:
        return DTYPES[name]
    if torch.cuda.is_available() and torch.cuda.get_device_capability()[0] >= 8:
        return torch.bfloat16
    return torch.float16


@dataclass
class Preset:
    """One [Section] from config.ini."""

    name: str
    path: str
    type: str  # voice_design | base | custom_voice
    dtype: str

    @property
    def available(self) -> bool:
        """Whether the weights are actually on disk.

        Presets are declared in config.ini whether or not they've been
        downloaded, so /v1/models can report a missing model as missing
        instead of the client discovering it through a load failure.
        """
        return Path(self.path).is_dir()


def load_presets(config_path: str) -> Dict[str, Preset]:
    parser = configparser.ConfigParser()
    if not parser.read(config_path):
        raise FileNotFoundError(f"No TTS config at {config_path}")
    presets = {}
    for name in parser.sections():
        section = parser[name]
        presets[name] = Preset(
            name=name,
            path=section["path"],
            type=section["type"],
            dtype=section.get("dtype", os.environ.get("TTS_DEFAULT_DTYPE", "auto")),
        )
    return presets


class VoiceRegistry:
    """Reference voices on disk, in TTS Audio Suite's layout.

    `<name>.wav` alongside `<name>.reference.txt` holding that clip's exact
    transcript. Deliberately the same convention the ComfyUI node writes, so
    voices designed there can be dropped into ./voices and used as-is.

    The transcript is not decoration: cloning runs in ICL mode by default,
    where the model conditions on reference text *and* reference audio
    together. A wrong transcript degrades the clone.
    """

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _confined(self, path: Path) -> Path:
        """`name` may legitimately contain "/" now (a caller-organized
        subfolder hierarchy), but must not be able to climb out of `root`
        via "../" -- same confinement convention app.py's
        _resolve_output_path already uses for output_path.
        """
        root = self.root.resolve()
        resolved = path.resolve()
        if resolved != root and root not in resolved.parents:
            raise ValueError(f"voice name resolves outside {self.root}")
        return path

    def path_for(self, name: str) -> Path:
        return self._confined(self.root / f"{name}.wav")

    def ref_text_path_for(self, name: str) -> Path:
        return self._confined(self.root / f"{name}.reference.txt")

    def exists(self, name: str) -> bool:
        return self.path_for(name).is_file()

    def list(self) -> List[Dict[str, Any]]:
        # Recursive: names may contain "/" (a caller-organized subfolder
        # hierarchy, e.g. "<book>/main_characters/<character>"), and the
        # returned `name` must be the full relative path (not just the
        # trailing filename) for exists()/save()/delete() to round-trip
        # correctly against a nested voice by name alone.
        voices = []
        for wav in sorted(self.root.rglob("*.wav")):
            name = wav.relative_to(self.root).with_suffix("").as_posix()
            ref_text = self.ref_text_path_for(name)
            info = sf.info(str(wav))
            voices.append(
                {
                    "name": name,
                    "path": str(wav),
                    "duration": round(info.duration, 2),
                    "sample_rate": info.samplerate,
                    "has_reference_text": ref_text.is_file(),
                    "reference_text": ref_text.read_text(encoding="utf-8").strip()
                    if ref_text.is_file()
                    else None,
                }
            )
        return voices

    def save(self, name: str, wav: np.ndarray, sample_rate: int, ref_text: str) -> Path:
        path = self.path_for(name)
        path.parent.mkdir(parents=True, exist_ok=True)  # `name` may contain "/" -- the subfolder isn't guaranteed to exist yet
        sf.write(str(path), wav, sample_rate)
        self.ref_text_path_for(name).write_text(ref_text.strip() + "\n", encoding="utf-8")
        return path

    def read_ref_text(self, name: str) -> Optional[str]:
        path = self.ref_text_path_for(name)
        return path.read_text(encoding="utf-8").strip() if path.is_file() else None

    def delete(self, name: str) -> bool:
        found = False
        for path in (self.path_for(name), self.ref_text_path_for(name)):
            if path.is_file():
                path.unlink()
                found = True
        return found


class TTSEngine:
    """Holds at most one Qwen3-TTS model, and swaps between presets on demand."""

    def __init__(self, config_path: str, voices_dir: str, idle_unload_seconds: int = 600):
        self.presets = load_presets(config_path)
        # The fixed /voices mount; a request naming a project gets that
        # project's registry instead (registry(), project_roots.py).
        self.voices = VoiceRegistry(Path(voices_dir))
        self._registries: Dict[str, VoiceRegistry] = {str(Path(voices_dir)): self.voices}
        self.idle_unload_seconds = idle_unload_seconds

        # Guards every model load/unload *and* every generate call. Generation
        # is GPU-bound and effectively serial anyway, so a plain mutex costs
        # nothing and removes any chance of a swap landing mid-generation.
        self._lock = threading.RLock()
        self._model: Optional[Qwen3TTSModel] = None
        self._loaded: Optional[Preset] = None
        # Keyed (voices root, voice name): two projects use the SAME registry
        # names for different clips, so a name alone would hand one project's
        # prompt to the other.
        self._clone_prompts: Dict[tuple, Any] = {}
        self._last_used = time.monotonic()
        self._load_seconds: Optional[float] = None

        if idle_unload_seconds > 0:
            threading.Thread(target=self._idle_watchdog, daemon=True).start()

    # -- introspection -----------------------------------------------------

    @property
    def loaded_model(self) -> Optional[str]:
        return self._loaded.name if self._loaded else None

    def status(self) -> List[Dict[str, Any]]:
        """Per-preset status, shaped like llama.cpp's /v1/models in ai-stack.

        Same {"id", "status": {"value": ...}} shape the LLM client already
        parses, so the pattern carries over to this server unchanged.
        """
        return [
            {
                "id": preset.name,
                "type": preset.type,
                "path": preset.path,
                "downloaded": preset.available,
                "status": {
                    "value": "loaded" if self._loaded and self._loaded.name == preset.name else "unloaded"
                },
            }
            for preset in self.presets.values()
        ]

    # -- lifecycle ---------------------------------------------------------

    def resolve(self, model: Optional[str], required_type: str) -> Preset:
        """Pick the preset to use for a request.

        An explicit name wins (and is checked against the type the endpoint
        needs, so a mismatch produces a clear error here rather than a cryptic
        one from deep inside qwen_tts). Otherwise the first downloaded preset
        of the right type is used, which is what lets a client call
        /v1/voice_clone without knowing the preset naming at all.
        """
        if model:
            if model not in self.presets:
                raise KeyError(f"Unknown model preset {model!r}. Known: {sorted(self.presets)}")
            preset = self.presets[model]
            if preset.type != required_type:
                raise ValueError(
                    f"Preset {model!r} is a {preset.type} model; this endpoint needs a {required_type} model."
                )
            return preset

        candidates = [p for p in self.presets.values() if p.type == required_type]
        if not candidates:
            raise KeyError(f"No {required_type} preset configured in config.ini")
        for preset in candidates:
            if preset.available:
                return preset
        raise FileNotFoundError(
            f"No {required_type} model is downloaded. Expected weights at: "
            + ", ".join(p.path for p in candidates)
        )

    def ensure_loaded(self, preset: Preset) -> Qwen3TTSModel:
        with self._lock:
            if self._loaded and self._loaded.name == preset.name:
                self._last_used = time.monotonic()
                return self._model

            if self._loaded:
                print(f"[engine] swapping {self._loaded.name} -> {preset.name}", flush=True)
                self._unload_locked()

            if not preset.available:
                raise FileNotFoundError(
                    f"Model {preset.name!r} is not downloaded -- expected weights at {preset.path}"
                )

            dtype = resolve_dtype(preset.dtype)
            device = "cuda:0" if torch.cuda.is_available() else "cpu"
            print(f"[engine] loading {preset.name} ({preset.type}) on {device} as {dtype}", flush=True)

            started = time.monotonic()
            self._model = Qwen3TTSModel.from_pretrained(
                preset.path,
                device_map=device,
                dtype=dtype,
                # sdpa rather than flash_attention_2: flash-attn isn't in the
                # image (it needs a compile toolchain), and sdpa is plenty for
                # a 1.7B model generating a line at a time.
                attn_implementation="sdpa",
            )
            self._load_seconds = time.monotonic() - started
            self._loaded = preset
            self._last_used = time.monotonic()
            print(f"[engine] loaded {preset.name} in {self._load_seconds:.1f}s", flush=True)
            return self._model

    def _unload_locked(self) -> None:
        self._model = None
        self._loaded = None
        # Prompts hold tensors produced by the model being dropped, so they go
        # with it -- keeping them would pin freed-model memory and, worse, feed
        # one model's speaker embeddings into another's generate call.
        self._clone_prompts.clear()
        self._load_seconds = None
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    def unload(self) -> bool:
        with self._lock:
            if not self._loaded:
                return False
            print(f"[engine] unloading {self._loaded.name}", flush=True)
            self._unload_locked()
            return True

    def _idle_watchdog(self) -> None:
        """Release VRAM after a stretch of inactivity.

        The pipeline this serves runs one stage at a time and expects VRAM back
        between stages. Without this, a finished TTS stage would keep holding
        the card while the next LLM stage tries to load.
        """
        while True:
            time.sleep(30)
            with self._lock:
                if self._loaded and (time.monotonic() - self._last_used) > self.idle_unload_seconds:
                    print(
                        f"[engine] {self._loaded.name} idle for {self.idle_unload_seconds}s, unloading",
                        flush=True,
                    )
                    self._unload_locked()

    # -- generation --------------------------------------------------------

    def generate_voice_design(self, model: Optional[str], **kwargs):
        preset = self.resolve(model, "voice_design")
        with self._lock:
            tts = self.ensure_loaded(preset)
            wavs, sr = tts.generate_voice_design(**kwargs)
            self._last_used = time.monotonic()
        return wavs, sr, preset.name

    def generate_custom_voice(self, model: Optional[str], **kwargs):
        preset = self.resolve(model, "custom_voice")
        with self._lock:
            tts = self.ensure_loaded(preset)
            wavs, sr = tts.generate_custom_voice(**kwargs)
            self._last_used = time.monotonic()
        return wavs, sr, preset.name

    def registry(self, root: Optional[Path] = None) -> VoiceRegistry:
        """The registry of one voices root (default: the fixed mount)."""
        if root is None:
            return self.voices
        key = str(root)
        if key not in self._registries:
            self._registries[key] = VoiceRegistry(Path(root))
        return self._registries[key]

    def generate_voice_clone(
        self,
        model: Optional[str],
        voice: Optional[str] = None,
        voices_root: Optional[Path] = None,
        ref_audio: Optional[str] = None,
        ref_text: Optional[str] = None,
        x_vector_only_mode: bool = False,
        instruct: Optional[str] = None,
        **kwargs,
    ):
        """Clone a voice, preferring a cached prompt for a registered voice.

        `voice` names an entry in the registry and is the fast path: its clone
        prompt is built on first use and reused for every later line. Passing
        `ref_audio`/`ref_text` directly still works for one-off synthesis, but
        pays the encode cost each call.

        `instruct` is a per-line delivery direction layered on top of the
        cloned voice (e.g. "Screaming with rage, voice breaking"). The public
        `generate_voice_clone` wrapper this normally calls never builds
        `instruct_ids` -- confirmed by reading it, it simply doesn't forward
        one to the underlying `model.generate()` -- even though nothing in
        `_build_talker_inputs` rejects `instruct_ids` alongside
        `voice_clone_prompt`. So when `instruct` is given, this drops to the
        same low-level `model.generate()` call directly (see
        `_generate_voice_clone_instruct`) instead of the wrapper.
        """
        preset = self.resolve(model, "base")
        registry = self.registry(voices_root)
        with self._lock:
            tts = self.ensure_loaded(preset)

            if voice:
                # The file's size and mtime are part of the key: a voice
                # replaced under the same name -- a regenerated clip, or a
                # worker's mirror receiving a new copy -- must never clone
                # from its old prompt.
                try:
                    st = registry.path_for(voice).stat()
                    identity = (st.st_size, st.st_mtime_ns)
                except OSError:
                    identity = None
                key = (str(registry.root), voice, identity)
                prompt = self._clone_prompts.get(key)
                if prompt is None:
                    if not registry.exists(voice):
                        raise FileNotFoundError(
                            f"Voice {voice!r} not registered -- expected {registry.path_for(voice)}"
                        )
                    registered_text = registry.read_ref_text(voice)
                    if registered_text is None and not x_vector_only_mode:
                        raise ValueError(
                            f"Voice {voice!r} has no {voice}.reference.txt. ICL cloning needs the "
                            "reference clip's transcript; pass x_vector_only_mode=true to skip it "
                            "at some cost to quality."
                        )
                    print(f"[engine] building clone prompt for voice {voice!r}", flush=True)
                    prompt = tts.create_voice_clone_prompt(
                        ref_audio=str(registry.path_for(voice)),
                        ref_text=registered_text,
                        x_vector_only_mode=x_vector_only_mode,
                    )
                    for old in [k for k in self._clone_prompts if k[:2] == key[:2]]:
                        del self._clone_prompts[old]      # an older copy of this voice
                    self._clone_prompts[key] = prompt
                prompt_items = prompt
            else:
                if not ref_audio:
                    raise ValueError("Either `voice` or `ref_audio` is required")
                prompt_items = tts.create_voice_clone_prompt(
                    ref_audio=ref_audio, ref_text=ref_text, x_vector_only_mode=x_vector_only_mode,
                )

            if instruct:
                text = kwargs.pop("text")
                language = kwargs.pop("language", None)
                wavs, sr = self._generate_voice_clone_instruct(
                    tts, prompt_items, text=text, language=language, instruct=instruct, **kwargs
                )
            elif voice:
                wavs, sr = tts.generate_voice_clone(voice_clone_prompt=prompt_items, **kwargs)
            else:
                wavs, sr = tts.generate_voice_clone(
                    ref_audio=ref_audio,
                    ref_text=ref_text,
                    x_vector_only_mode=x_vector_only_mode,
                    **kwargs,
                )
            self._last_used = time.monotonic()
        return wavs, sr, preset.name

    def _generate_voice_clone_instruct(
        self,
        tts: Qwen3TTSModel,
        prompt_items,
        text,
        language,
        instruct: str,
        **kwargs,
    ):
        """Clone + instruct via `model.generate()` directly -- probe-tested in
        the ai-audiobook scratchpad (instruct_clone_test*.py) across several
        rounds before landing here; see TTS_SETUP.md / PROJECT_PLAN.md for the
        tuning history (reference clip length, instruct phrasing, temperature).
        Mirrors `generate_voice_clone`'s own input-construction and decode
        logic, just adding `instruct_ids` into the mix.
        """
        texts = text if isinstance(text, list) else [text]
        languages = language if isinstance(language, list) else [language or "Auto"] * len(texts)
        if len(prompt_items) == 1 and len(texts) > 1:
            prompt_items = prompt_items * len(texts)

        voice_clone_prompt_dict = tts._prompt_items_to_voice_clone_prompt(prompt_items)
        ref_ids = [
            None if not it.ref_text else tts._tokenize_texts([tts._build_ref_text(it.ref_text)])[0]
            for it in prompt_items
        ]
        input_ids = tts._tokenize_texts([tts._build_assistant_text(t) for t in texts])
        instruct_tok = tts._tokenize_texts([tts._build_instruct_text(instruct)])[0]
        instruct_ids = [instruct_tok] * len(texts)

        talker_codes_list, _ = tts.model.generate(
            input_ids=input_ids,
            instruct_ids=instruct_ids,
            ref_ids=ref_ids,
            voice_clone_prompt=voice_clone_prompt_dict,
            languages=languages,
            **kwargs,
        )

        codes_for_decode = []
        for i, codes in enumerate(talker_codes_list):
            ref_code_list = voice_clone_prompt_dict.get("ref_code")
            if ref_code_list is not None and ref_code_list[i] is not None:
                codes_for_decode.append(torch.cat([ref_code_list[i].to(codes.device), codes], dim=0))
            else:
                codes_for_decode.append(codes)

        wavs_all, fs = tts.model.speech_tokenizer.decode([{"audio_codes": c} for c in codes_for_decode])

        wavs_out = []
        for i, wav in enumerate(wavs_all):
            ref_code_list = voice_clone_prompt_dict.get("ref_code")
            if ref_code_list is not None and ref_code_list[i] is not None:
                ref_len = int(ref_code_list[i].shape[0])
                total_len = int(codes_for_decode[i].shape[0])
                cut = int(ref_len / max(total_len, 1) * wav.shape[0])
                wavs_out.append(wav[cut:])
            else:
                wavs_out.append(wav)
        return wavs_out, fs

    def cached_voice_prompts(self, voices_root: Optional[Path] = None) -> List[str]:
        root = str(self.registry(voices_root).root)
        return sorted({key[1] for key in self._clone_prompts if key[0] == root})

    def drop_cached_prompt(self, voice: str, voices_root: Optional[Path] = None) -> None:
        with self._lock:
            root = str(self.registry(voices_root).root)
            for key in [k for k in self._clone_prompts if k[:2] == (root, voice)]:
                del self._clone_prompts[key]
