import json
import time
from pathlib import Path

import httpx
from openai import APIError, OpenAI

import endpoints
import vault

# The router's address is configurable (Import -> Advanced) and resolved per
# call through endpoints.py, so pointing this at a different machine takes
# effect on the next request rather than on the next restart. This constant
# is only the fallback, and is defined there so the two can't drift.
DEFAULT_BASE_URL = endpoints.SERVICES["llm"]["default"]


def _resolve(base_url: str = None) -> str:
    return base_url or endpoints.base_url("llm")


# The router now serves two presets against the same weights (see
# ai-stack/models/config.ini): DEFAULT_MODEL is ctx-size=36864 split across
# parallel=3 slots (n_ctx_slot=12288 each, confirmed via server logs) for
# small, independently-parallelizable calls (scene chunking, per-chapter
# extraction); BIG_CONTEXT_MODEL is ctx-size=256000 with parallel=1 -- one
# slot, the model's full context, for the single-shot Phase B1/B2 calls that
# need to see the whole book's notes at once. --models-max 1 means only one
# of the two is ever resident in VRAM; the router swaps between them like
# any other idle-unload, so picking a model= per call is enough.
#
# Slot count vs. tokens/slot was tuned by direct measurement, not guessed:
#   parallel=8, ctx-size=32000 (4096/slot): 14266MiB used, and every real
#     request truncated at the 4096-token wall regardless of max_tokens --
#     this model's reasoning length is variable enough to blow through it.
#   parallel=8, ctx-size=256000 (32000/slot, i.e. "give every slot what
#     BIG_CONTEXT_MODEL gets"): hard OOM at load (CUDA cudaMalloc failed).
#     KV-cache-per-token cost is real once slot count is held fixed, it's
#     just not the dominant cost when slot count also varies.
#   parallel=4, ctx-size=32000 (8192/slot): 13343MiB used (less than 8
#     slots, despite more tokens/slot each -- n_slots dominates VRAM more
#     than n_ctx does), but still ~46% of real chunk requests truncated at
#     the 8192 wall over a real multi-unit run.
#   parallel=3, ctx-size=36864 (12288/slot): 13107MiB used -- the best
#     headroom of the three that loaded (~3.2GB free) -- chosen to test
#     whether 12288 tokens/slot gets the truncation rate down further.
#
# Since each alias's slot count is a fixed fact of the running server config
# (not something that varies with live VRAM once the model's already
# loaded -- all of a model's slots are pre-allocated in one shot at load
# time), callers should size their own parallel worker count directly off
# this rather than off live-free-VRAM math:
# that math answers "how much *unallocated* VRAM is there", which undercounts
# once a model's slots are already resident and paid for, and can't prevent
# an OOM at load time either way (that's a server-config concern, not a
# per-request one). Confirmed directly: it computed exactly 1 worker for
# DEFAULT_MODEL once already loaded, serializing 8 configured slots down to
# one thread's worth of real concurrency.

# Superseded the plain QAT alias after direct benchmarking (3-unit and 5-unit
# partial-book runs) found: MTP speculative decoding alone was a ~1.76x wall-
# clock win over the plain QAT baseline with no measurable content-quality
# loss (diffed line-by-line against baseline output -- word counts matched
# within <1%, and every apparent "difference" traced back to chunking
# granularity or alias-naming choice, not misattribution or dropped
# content); going from 3 to 5 parallel slots on top of that added another
# ~1.44x aggregate throughput (measured via lines/min across a 5-unit run,
# since per-slot speed drops as more slots contend for the same memory
# bandwidth -- this workload is bandwidth-bound, not compute-bound, so
# aggregate throughput across all slots is the number that matters for
# whole-book processing time, not any single slot's own tok/s). ctx-size is
# sized at 20000 tokens/slot (100000 total / 5 slots) -- deliberately above
# the real worst case (CHUNK_MAX_TOKENS=10000 completion + ~2500-token
# prompt observed in practice) rather than the historical 12288/slot, which
# was tight enough to hit the completion cap and force a handful of
# split-retries.
# 3 workers x 100096 tokens/slot. Phase A extraction genuinely needs a big
# slot: a long unit's prompt (unit text + the known_characters index, which
# grows with every book added to a series + template) once reached ~18.4k of
# prefill against a 20k slot, leaving no room for the completion -- 5 units
# failed unrecoverably that way, at any retry count.
#
# Every preset was resized after measuring what the card actually holds,
# replacing a set of numbers that had been picked to be "safe" and then left
# alone. Four loads of this same model+draft, reading the llama-server
# process's own VRAM (not the card total -- see _qwen_tts_vram_mib for why
# that distinction bites) fit to under 1%:
#
#     VRAM_MiB = 7016 + 14.02 * (total_ctx / 1000) + 214 * n_slots
#
# So weights+draft are a fixed ~7.0GB, KV costs ~14MiB per 1k tokens, and each
# slot adds ~214MiB of non-KV overhead. Two things follow that the old numbers
# got wrong:
#
#   * ctx-size is the TOTAL allocation; each slot gets ctx-size / parallel.
#     KV therefore scales with the total and is nearly indifferent to how it
#     is split, so more workers is close to free as long as the total fits.
#   * 256k is the model's PER-SEQUENCE attention limit, not a cap on the
#     total. Above one worker the only real constraint is VRAM, which is why
#     300000 total is legal even though no single slot may exceed 256k.
#
# Every 12B preset now targets 300000 total, chosen with headroom rather than
# at the ~380000 the fit allows. Measured on load, against ~3.0GB of desktop:
#
#     3 x 100096   11600 MiB   1798 MiB card free
#     4 x  75008   11800 MiB   1598 MiB card free
#     5 x  60160   12038 MiB   1317 MiB card free
#
# The binding risk is NOT the model, it is the desktop: browser video and
# Electron apps have crashed before with a big model resident (see
# PROJECT_PLAN), and the desktop moved ~470MiB during this very measurement.
# That is the reason for 300000 rather than 380000.
#
# It used to also be the reason to prefer 3 workers over 5. That no longer
# follows: all three 12B presets were resized to the same 300000 TOTAL, so
# their KV allocation is identical and only the per-slot compute buffer
# differs -- about 214MiB each by the measured fit, so five slots cost roughly
# 430MiB more than three, not the multiple the old wording implied.
#
# 5 workers is therefore the default: same VRAM to within half a gigabyte,
# and every stage that runs on this preset is a batch of independent calls
# where slot count is the throughput lever. 60000 per slot remains ample --
# the largest measured prompts are Phase A at ~13,500 tokens and speaker
# resolution at ~20,800, both far inside it once resolve_max_tokens has taken
# its cut. Stages needing one enormous slot use BIG_CONTEXT_MODEL instead,
# which is unaffected by this.
DEFAULT_MODEL = "Gemma 4 12B QAT Q4_K_XL - 60k x5 - MTP"
DEFAULT_MODEL_PARALLEL_SLOTS = 5
# NOTE: this string must match a preset the router actually serves. It did
# not for six days: the preset was renamed to "... - MTP - Big Context MTP"
# on 2026-08-15 when the MTP build replaced the non-MTP one, and this constant
# was not updated. Every Phase B1/B2 call then failed all its retries and fell
# back silently -- clustering degraded to one cluster per note and produced a
# cast of 539 entries for 116 people. It stayed invisible because B1's result
# is checkpointed and reused whenever the note set is unchanged, so the broken
# call was skipped on every run until a re-cook changed the notes. See
# assert_model_available below, which turns this class of mistake into an
# immediate, named error.
BIG_CONTEXT_MODEL = "Gemma 4 12B QAT Q4_K_XL - 256k - MTP"
# MTP speculative decoding at the full 256k context, replacing the non-MTP
# Big Context preset outright (removed from config.ini) after a direct
# measurement: same prompt, same 256k ctx-size, ~2.06x throughput (62.7 ->
# 128.9 tok/s) for only ~454MB more VRAM (~2.9GB headroom remained loaded)
# -- no context-size tradeoff needed, so there was no reason to keep both.
BIG_CONTEXT_MODEL_PARALLEL_SLOTS = 1
# For genuinely sequential work (e.g. a single-chapter rerun via
# scene_chunking.run_chapter_chunks, where chunks within one chapter must
# run in order for rolling-tail continuity) -- DEFAULT_MODEL's 5-way split
# gives one active request 1/5th the context for no benefit when nothing
# else is running concurrently against the same 4 idle slots.
SEQUENTIAL_MODEL = "Gemma 4 12B (QAT) - MTP - 1 Worker"
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "AI Prompts"
# DEFAULT_MODEL's weight size per /v1/models. Not currently consumed by any
# worker-sizing decision (those now use *_PARALLEL_SLOTS above instead, see
# the comment there for why) -- kept for any future resource_monitor-style
# use (e.g. VisionWorker, which won't have a fixed-slot server to key off).
MODEL_WEIGHTS_BYTES = 6_960_054_464


def load_prompt(name: str) -> str:
    """Read a prompt file from the AI Prompts/ folder."""
    return (PROMPTS_DIR / name).read_text(encoding="utf-8")


LLAMA_CONFIG_PATH = vault.env_path("AUDIOBOOK_LLAMA_CONFIG", "/mnt/SteamSSD/ai-stack/models/config.ini")


def list_presets(base_url: str = None) -> list:
    """Every preset the router exposes, enriched with the two numbers that
    actually decide whether a stage can succeed: how many requests run in
    parallel, and how large each one's slot is.

    `ctx-size` in llama.cpp's config is the TOTAL KV allocation, divided by
    `parallel` (n_ctx_seq = ctx-size / parallel, padded) -- so the headline
    number in the config is NOT what a single request gets. Reporting
    ctx_per_slot directly avoids the trap that cost real failures here: the
    "5 Workers" preset reads as 100000 but gives each request 20000, and an
    extraction prompt of 20,706 tokens overflowed it before generating a
    single token.

    Falls back to names-only if the config file isn't readable (it belongs
    to the ai-stack deployment, not this project).
    """
    try:
        response = httpx.get(f"{_resolve(base_url)}/models", timeout=15)
        response.raise_for_status()
        available = [m["id"] for m in response.json().get("data", [])]
    except (httpx.HTTPError, KeyError, ValueError):
        available = []

    parsed = {}
    if LLAMA_CONFIG_PATH.is_file():
        section = None
        try:
            for raw in LLAMA_CONFIG_PATH.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if line.startswith(";") or line.startswith("#"):
                    continue
                if line.startswith("[") and line.endswith("]"):
                    section = line[1:-1]
                    parsed[section] = {}
                elif section and "=" in line:
                    key, _, value = line.partition("=")
                    parsed[section][key.strip()] = value.strip()
        except OSError:
            parsed = {}

    presets = []
    for name in available:
        cfg = parsed.get(name, {})
        try:
            ctx = int(cfg.get("ctx-size", 0))
        except ValueError:
            ctx = 0
        try:
            par = int(cfg.get("parallel", 1))
        except ValueError:
            par = 1
        presets.append({
            "id": name,
            "parallel": par or 1,
            "ctx_size": ctx,
            "ctx_per_slot": (ctx // (par or 1)) if ctx else None,
            "is_default": name == DEFAULT_MODEL,
        })
    return presets


def is_model_loaded(model: str = DEFAULT_MODEL) -> bool:
    """Check the router's live status for `model` -- "loaded" vs "sleeping"/"unloaded".

    The server sleeps idle models (--sleep-idle-seconds), so whether a
    model's weights are currently resident in VRAM can't be assumed either
    way. Originally used to decide whether to count the model's own weight
    size against free VRAM for a worker-count computation -- that specific
    use was retired (see *_PARALLEL_SLOTS above), but this stays useful
    on its own for anything that needs to know load state before acting
    (e.g. anticipating a reload's latency cost).
    """
    try:
        response = httpx.get(f"{_resolve()}/models", timeout=10)
        response.raise_for_status()
    except httpx.HTTPError:
        return False
    for entry in response.json().get("data", []):
        if entry.get("id") == model:
            return entry.get("status", {}).get("value") == "loaded"
    return False


def is_context_exceeded_error(error: APIError) -> bool:
    """True if `error` looks like the server rejecting a request for
    exceeding its configured context window -- a real capacity problem, not
    a transient one, so retrying the exact same request won't help. Callers
    should surface this to the user instead of silently burning through
    retries (observed directly: "Context size has been exceeded.", a 500
    from the server, when a request's prompt+completion together exceeded
    its context budget).
    """
    message = str(getattr(error, "message", "") or error).lower()
    body = getattr(error, "body", None)
    if isinstance(body, dict):
        message += " " + str(body.get("error", {}).get("message", "")).lower()
    return "context" in message and ("exceed" in message or "too large" in message or "too long" in message)


def chat(
    prompt: str,
    system: str = None,
    model: str = DEFAULT_MODEL,
    max_tokens: int = 4096,
    reasoning_effort: str = None,
    temperature: float = None,
    label: str = "chat",
    progress_callback=None,
) -> str:
    """Single-turn chat call to the local llama.cpp server; returns final content.

    max_tokens needs real headroom: the served model reasons in a separate
    `reasoning_content` field before producing `content`, and a too-small
    budget gets spent entirely on reasoning with empty final content. Open-
    ended analytical tasks (e.g. "find the scene breaks in this text") can
    reason for thousands of tokens even at reasoning_effort="low" -- observed
    directly against this server, quite variable run to run -- so give those
    callers a generous max_tokens rather than relying on effort alone.

    Prints one line per call with the server's own reported speed (llama.cpp
    returns a `timings` field beyond the standard OpenAI schema -- confirmed
    it survives through the openai client as response.timings/model_extra,
    so this is real server-reported throughput, not something computed
    client-side from wall-clock alone). Without this, the only way to see
    per-call progress or inference speed was to shell into the container's
    own logs -- not something a caller of this module should have to do.

    `progress_callback`, when given, receives the same info as a structured
    event dict (`{"message": ..., "tok_s": ...}`) *instead of* the print --
    lets a caller (e.g. the web backend) surface real inference speed to a
    UI. The print still happens when no callback is given (plain CLI use,
    e.g. main.py) -- found live that leaving both on for the web backend
    just double-reports every call, once to its own terminal and once to
    the browser's console panel that already renders this same event.
    """
    client = OpenAI(base_url=_resolve(), api_key="not-needed")
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    extra_body = {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
    kwargs = {"temperature": temperature} if temperature is not None else {}
    t0 = time.monotonic()
    response = client.chat.completions.create(
        model=model, messages=messages, max_tokens=max_tokens, extra_body=extra_body, **kwargs
    )
    elapsed = time.monotonic() - t0
    timings = getattr(response, "timings", None) or {}
    n_tokens = timings.get("predicted_n")
    tok_s = timings.get("predicted_per_second")
    # Prefill (prompt processing) timing + cache-hit count -- llama.cpp
    # reports these in the same `timings` object as the predicted_* fields
    # above but they went unread until now, so prefill cost was completely
    # invisible (only decode speed was ever surfaced). `cache_n` is how
    # many of `prompt_n`'s tokens were served from the server's own
    # per-slot prompt cache (llama.cpp's built-in longest-common-prefix
    # reuse, already active by default -- confirmed live, no server config
    # needed) rather than actually reprocessed.
    prompt_n = timings.get("prompt_n")
    prompt_ms = timings.get("prompt_ms")
    prompt_tok_s = timings.get("prompt_per_second")
    cache_n = timings.get("cache_n")
    # Whether the model stopped because it was finished or because it hit
    # max_tokens. This was discarded entirely, and the difference is the
    # difference between "the answer" and "most of the answer" -- a response
    # cut off mid-JSON fails to parse exactly like a malformed one, so a cap
    # set too low presents as a mysterious parse failure and a retry, never
    # as "the budget was too small". Cost real time to diagnose on scene
    # chunking, where every failing call was landing on exactly 10000 tokens.
    finish_reason = None
    reasoning_chars = 0
    try:
        choice = response.choices[0]
        finish_reason = choice.finish_reason
        # The server puts thinking in its own field before `content`. It was
        # read and thrown away, so the cost of thinking was invisible per
        # call and had to be reconstructed by subtracting the answer's size
        # from the generated total -- which is how a measured 90% reasoning
        # share on scene chunking was found, well after the fact.
        #
        # Worth surfacing rather than inferring, because reasoning_effort is
        # not a reliable bound on this server (see above: thousands of tokens
        # even at "low", quite variable run to run). A per-call number makes
        # choosing an effort level an empirical question instead of a guess.
        reasoning = getattr(choice.message, "reasoning_content", None)
        if reasoning is None and getattr(choice.message, "model_extra", None):
            reasoning = choice.message.model_extra.get("reasoning_content")
        reasoning_chars = len(reasoning or "")
    except (AttributeError, IndexError):
        pass
    hit_cap = finish_reason == "length"
    reasoning_tokens = int(reasoning_chars / CHARS_PER_TOKEN) if reasoning_chars else 0

    if n_tokens is not None and tok_s is not None:
        message = f"[{label}] {n_tokens} tokens in {elapsed:.1f}s ({tok_s:.1f} tok/s)"
        if prompt_n is not None and prompt_ms is not None:
            message += f" -- prefill {prompt_n}tok ({cache_n or 0} cached) in {prompt_ms:.0f}ms"
        if reasoning_tokens and n_tokens:
            message += f" -- reasoning ~{reasoning_tokens} ({reasoning_tokens / n_tokens * 100:.0f}%)"
        if hit_cap:
            message += f" -- TRUNCATED: hit the {max_tokens}-token output cap"
    else:
        message = f"[{label}] done in {elapsed:.1f}s (no timings reported)"
    if progress_callback:
        progress_callback({
            "message": message, "tok_s": tok_s, "n_tokens": n_tokens,
            "prompt_n": prompt_n, "prompt_ms": prompt_ms, "prompt_tok_s": prompt_tok_s, "cache_n": cache_n,
            "finish_reason": finish_reason, "hit_token_cap": hit_cap,
            "reasoning_tokens": reasoning_tokens,
        })
    else:
        print(f"    {message}")
    return response.choices[0].message.content or ""


def _embedded_json(cleaned: str, opener: str, closer: str):
    """Parse the outermost opener..closer span inside `cleaned`.

    Strict parsing requires the WHOLE response to be JSON, so a single line
    of preamble ("Here is the JSON:") throws away an otherwise perfect
    answer -- the retry usually produces the same shape, and the stage then
    splits or falls back. Only tried after strict parsing fails, so a clean
    response is unaffected.
    """
    start, end = cleaned.find(opener), cleaned.rfind(closer)
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        return json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError:
        return None


def parse_json_array(response: str):
    """Strip common ```json fences and parse; None if not a JSON array."""
    cleaned = response.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        parsed = _embedded_json(cleaned, "[", "]")
    return parsed if isinstance(parsed, list) else None


def parse_json_object(response: str):
    """Strip common ```json fences and parse; None if not a JSON object."""
    cleaned = response.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        parsed = _embedded_json(cleaned, "{", "}")
    return parsed if isinstance(parsed, dict) else None


# How many tokens a single call may generate before it is treated as a
# runaway. This is a LATENCY bound, not an estimate of how big an answer
# should be -- at the ~85 tok/s observed on this hardware it is about six
# minutes for one stalled call, against the ~19 a full 100k slot would allow.
#
# Output length is not a function of the input: reasoning length in
# particular is long-tailed, so a cap sized to "how big should this answer
# be" does not bound a cost, it selects which fraction of that distribution
# fails. Measured live on scene chunking: a 10,000-token cap against a
# 100,096-token slot, prompt under 1,000 tokens, and every failure landing on
# exactly 10,000 -- ~96k of the slot unused while calls died at the ceiling.
DEFAULT_RUNAWAY_CEILING = 32000

# Held back from the slot for the prompt's own growth (a rolling tail, a
# character list that grows with a series) and for tokenizer estimate error.
OUTPUT_MARGIN_TOKENS = 4000

# Rough bytes-per-token for English prose with this vocab. Only used to keep
# max_tokens inside the slot, so an estimate is fine -- OUTPUT_MARGIN_TOKENS
# absorbs the error, and being wrong low simply leaves more headroom.
CHARS_PER_TOKEN = 3.5


def slot_size(model: str = None, base_url: str = None) -> int | None:
    """The per-request context of `model`'s preset, or None if unknown.

    This is ctx_per_slot, not ctx-size: llama.cpp divides the total KV
    allocation by `parallel`, so the headline number in the config is not
    what a single request gets. See list_presets.
    """
    try:
        for preset in list_presets(base_url):
            if preset["id"] == (model or DEFAULT_MODEL):
                return preset.get("ctx_per_slot")
    except Exception:
        return None
    return None


def resolve_max_tokens(prompt: str, model: str = None, ceiling: int = None,
                       base_url: str = None) -> int:
    """How many tokens this call may generate.

    `ceiling` is the stage's own latency tolerance -- one call of B1 per book
    can afford minutes, one of hundreds of chunking calls cannot. The slot is
    the hard limit: a max_tokens larger than the slot can serve after the
    prompt is not generous, it is a guaranteed context-exceeded error. That is
    not hypothetical -- CLUSTER_MAX_TOKENS is 124,000, which fits its 256k
    slot but is impossible on a 60,160 one, so B1 run on a many-worker preset
    would fail every call before generating a token.

    Returns the smaller of the two, never below MIN_OUTPUT_TOKENS: a budget
    too small to hold any useful answer should fail loudly on the response,
    not be quietly clamped to something unusable.
    """
    ceiling = DEFAULT_RUNAWAY_CEILING if ceiling is None else ceiling
    slot = slot_size(model, base_url)
    if not slot:
        return ceiling
    room = slot - int(len(prompt) / CHARS_PER_TOKEN) - OUTPUT_MARGIN_TOKENS
    return max(MIN_OUTPUT_TOKENS, min(ceiling, room))


MIN_OUTPUT_TOKENS = 512


class ModelNotServedError(RuntimeError):
    """A configured preset name does not exist on the router."""


_served_cache: dict = {}


def assert_model_available(model: str, base_url: str = None) -> None:
    """Raise if `model` is not a preset the router serves.

    Exists because a stale preset name is indistinguishable from a flaky
    server at the call site: both surface as a failed request, both burn
    every retry, and both end in a silent fallback. The difference is that
    one will never succeed, no matter how many times it is retried or how
    long the user waits.

    Cached per (base_url, name) for the process lifetime -- a name that
    resolves once will not stop existing mid-run, and a name that does not
    resolve should fail on every attempt rather than re-query per retry.
    Never blocks the call on a lookup failure: if the model list itself
    cannot be fetched, that is the server being unreachable, which the
    normal error path already reports properly.
    """
    key = (base_url, model)
    if not model or _served_cache.get(key):
        return
    try:
        served = {p["id"] for p in list_presets(base_url)}
    except Exception:
        return
    if model in served:
        _served_cache[key] = True
        return
    close = [s for s in served if model.split(" - ")[0] in s]
    hint = f" Did you mean one of: {close}?" if close else f" Served: {sorted(served)}"
    raise ModelNotServedError(f"The router does not serve a model named {model!r}.{hint}")


def chat_with_retry(prompt: str, max_tokens: int, max_retries: int, label: str, parse_fn, **chat_kwargs):
    """chat() + parse_fn(response), retried on a parse failure or transient
    API error -- except a context-exceeded error, which means the prompt
    itself is too large for the model's context window and retrying the
    exact same prompt will just fail the same way again, so it's surfaced
    to the user immediately (clear feedback on *why*) instead of silently
    burning through every retry first. Returns parse_fn's result, or None
    if every attempt failed.
    """
    # Before spending retries: a name the router does not serve can never
    # succeed, and the resulting silent fallback is far more expensive to
    # diagnose than a loud failure here.
    #
    # `or DEFAULT_MODEL` is the whole point. chat() defaults its `model`
    # argument to DEFAULT_MODEL, so a caller that names no preset is still
    # asking for a specific one -- and passing the bare None straight through
    # meant the guard returned immediately and never checked the name almost
    # every stage actually uses. Found live: DEFAULT_MODEL was left pointing
    # at a preset that had been renamed, and instead of one loud
    # ModelNotServedError, every orphan-speaker inference failed
    # individually and reported itself as "every retry returned an invalid
    # response" -- a config error wearing the costume of a model that could
    # not make up its mind.
    assert_model_available(chat_kwargs.get("model") or DEFAULT_MODEL, chat_kwargs.get("base_url"))

    # The caller's max_tokens is a CEILING (its own latency tolerance), not
    # the budget. The budget is whatever the slot can actually serve after
    # this prompt -- see resolve_max_tokens for why a ceiling larger than the
    # slot is a guaranteed failure rather than generosity.
    max_tokens = resolve_max_tokens(
        prompt, chat_kwargs.get("model"), ceiling=max_tokens,
        base_url=chat_kwargs.get("base_url"),
    )

    for attempt in range(max_retries):
        try:
            response = chat(prompt, max_tokens=max_tokens, label=label, **chat_kwargs)
        except APIError as e:
            if is_context_exceeded_error(e):
                print(f"  {label}: prompt too large for the model's context window ({len(prompt)} chars) -- {e}")
                return None
            print(f"  {label}: API error on attempt {attempt + 1}/{max_retries}: {e!r}")
            continue
        parsed = parse_fn(response)
        if parsed is not None:
            return parsed
        # A parse failure used to be completely silent: the response was
        # discarded, the attempt retried, and the only visible consequence
        # was a stage giving up much later (scene chunking splitting a chunk
        # in half, B1 falling back to one cluster per note). With
        # finish_reason now distinguishing truncation, everything reaching
        # here is a CONTENT problem -- a preamble, prose instead of JSON, a
        # refusal -- and the response is the only evidence of which. Log a
        # bounded snippet so the next occurrence is diagnosable instead of
        # being reconstructed from downstream symptoms.
        snippet = " ".join((response or "").split())[:200] or "(empty response)"
        note = (f"  {label}: response did not parse on attempt "
                f"{attempt + 1}/{max_retries} -- {snippet}")
        if chat_kwargs.get("progress_callback"):
            chat_kwargs["progress_callback"]({"message": note, "parse_failure": True})
        else:
            print(note)
    return None
