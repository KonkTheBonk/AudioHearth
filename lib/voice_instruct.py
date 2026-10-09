"""Turns an enriched character profile into VoiceDesign/instruct strings.

Split into two builders per a hard rule from Qwen's own VOICE_REFERENCE.md:
"Never mix acoustic (Section I) and behavioral (Section II-IV) descriptors
in the description field." Their own ablation (the "Bright Tenor
Investigation") found that a single tonal-brightness term ("bright") and a
single behavioral-energy term ("youthful energy") are each stable *alone*
but interact destructively together -- the model flails between
interpretations. Their Round 1 test also rated pure scene/context framing
("suited for audiobook narration") the worst-performing strategy of all
(voice identity drifted line to line).

The two builders map onto the pipeline's existing two TTS stages:

- `build_voice_design_instruct()` -- stage 5 (`tts.design_voice`). Pure
  Section I: register (bass/baritone/tenor or alto/mezzo-soprano/soprano) +
  timbre/texture + the demographic anchor (age, sex, pitch) VoiceDesign has
  no other way to receive. No emotion, no speed, no use-case/context --
  those destabilize identity per the finding above. One reference clip per
  character, not per emotion.
- `build_delivery_instruct()` -- stage 6 (`tts.synthesize`'s own separate
  `instruct` param, layered on the cloned identity at per-line generation
  time). Pure Section II/III: emotion + pacing, nothing acoustic.

Both stay pure string templating -- every character-level field (is_human,
age_bucket, age_number, pitch, characteristics) is resolved once, up front,
by enrich_cast_voices.py and cached on the character. Same inputs always
produce the same output, which is required for the clone-reference
consistency this whole approach depends on (see PROJECT_PLAN.md Open
Decisions).
"""
import re
from typing import List

AGE_BUCKETS = ["child", "teenager", "young_adult", "middle_aged", "senior"]


def _bucket_of_years(n: int) -> str:
    return ("child" if n <= 12 else "teenager" if n <= 18 else "young_adult" if n <= 35
            else "middle_aged" if n <= 55 else "senior")


# Decade words, as the years they stand for ("late" moves thirty to 38 below).
_DECADES = {"twent": 20, "thirt": 30, "fort": 40, "fift": 50, "sixt": 60, "sevent": 70, "eight": 80, "ninet": 90}
_KEYWORDS = (
    (r"\bmiddle[- ]aged?\b", "middle_aged"),
    (r"\belderly\b|\bold (?:man|woman|lady|men|women)\b|\bsenior citizen\b|\bgeriatric\b", "senior"),
    (r"\bteen(?:ager|age|aged)?s?\b|\badolescen", "teenager"),
    (r"\byoung adult\b", "young_adult"),
    (r"\bchild\b|\btoddler\b|\blittle (?:girl|boy)\b", "child"),
)


def age_bucket_of(age) -> "str | None":
    """The bucket an identity's age TEXT plainly states, or None when it
    states none or several ("unknown", "adult", "middle-aged or elderly").

    Measured (2026-10-09): given "twenty-something-year-old", enrichment chose
    middle_aged / 42 with no override reason, and a voice designed "in her
    early forties". Enrichment is told to map a clear age directly; this is
    what lets code check that it did. Deliberately narrow -- "kid", "boy",
    "young" are often how others address an adult (see the extraction
    prompt), and an age above 120 is a non-human's to judge.
    """
    text = str(age or "").lower()
    found = set()
    for pattern, bucket in _KEYWORDS:
        if re.search(pattern, text):
            found.add(bucket)
    text = re.sub(r"\bmiddle[- ]aged?\b", " ", text)
    for m in re.finditer(r"(?<![\d,.])(\d{1,3})(?:'?s)?(?![\d,.])", text):
        n = int(m.group(1))
        if 1 <= n <= 120:
            late = re.search(r"\blate\W*$", text[:m.start()])
            found.add(_bucket_of_years(n + 8 if late and n % 10 == 0 else n))
    for m in re.finditer(r"\b(twent|thirt|fort|fift|sixt|sevent|eight|ninet)(?:y|ies)\b", text):
        late = re.search(r"\blate\W*$", text[:m.start()])
        found.add(_bucket_of_years(_DECADES[m.group(1)] + (8 if late else 0)))
    if re.search(r"\b(?:thir|four|fif|six|seven|eigh|nine)teen\b", text):
        found.add("teenager")
    if re.search(r"\b(?:five|six|seven|eight|nine|ten|eleven|twelve)[- ]years?[- ]old\b", text):
        found.add("child")
    return found.pop() if len(found) == 1 else None
PITCH_VALUES = ["high", "medium", "low", "slightly_high", "slightly_low"]
CHARACTERISTICS_VOCAB = ["resonant", "crisp", "husky", "mellow", "sweet", "deep", "powerful"]

# Separate vocabulary for non-human characters (aliens, mythical creatures,
# robots, animals given speech, ...) -- picked instead of, not alongside,
# CHARACTERISTICS_VOCAB (see prompt_to_enrich_voice_profile). Still Section I
# texture terms, just an out-of-training-distribution vocabulary -- the
# alien-voice generation attempt itself was investigated separately and
# parked as a likely model limitation (see TTS_SETUP.md); this vocab stays
# in place for whatever eventually consumes is_human=False.
NON_HUMAN_CHARACTERISTICS_VOCAB = ["guttural", "metallic", "otherworldly", "ethereal", "synthetic", "alien"]

# Age x sex -> default pitch, per the vocal-physiology reasoning worked out
# during prompt-format testing: prepubescent children cluster together
# regardless of sex, adult male F0 drops well below adult female post-puberty,
# and elderly voices drift toward each other from opposite directions. Only a
# default -- prompt_to_enrich_voice_profile overrides it when a character's
# own voice_description gives explicit textual evidence (e.g. "gravelly").
PITCH_DEFAULTS = {
    "child":       {"male": "high", "female": "high", "unknown": "high"},
    "teenager":    {"male": "slightly_high", "female": "high", "unknown": "slightly_high"},
    "young_adult": {"male": "medium", "female": "slightly_high", "unknown": "medium"},
    "middle_aged": {"male": "low", "female": "slightly_high", "unknown": "medium"},
    "senior":      {"male": "low", "female": "medium", "unknown": "medium"},
}

# Vocal register by sex x pitch -- the "lead with register" anchor
# VOICE_REFERENCE.md's Round 1 found won outright over every other
# description strategy tested (persona, technical, emotion-only,
# context/scene). Human only: there's no clean operatic-register equivalent
# for a non-human voice, so is_human=False skips this term entirely rather
# than forcing one.
REGISTER_MAP = {
    "male":   {"low": "bass", "slightly_low": "bass", "medium": "baritone", "slightly_high": "tenor", "high": "tenor"},
    "female": {"low": "alto", "slightly_low": "alto", "medium": "mezzo-soprano", "slightly_high": "soprano", "high": "soprano"},
}

# One (emotion1, emotion2, speed) triple per prompt_to_run_on_chunk's
# per-line `emotion` tag -- deliberately sized for breadth across genres,
# not fit to any one book's actual emotional distribution (a war/survival
# narrative like the test book barely exercises "joyful", but a different
# book will) -- see PROJECT_PLAN.md Open Decisions for the frequency
# analysis that led here. "urgent" was considered and dropped: it's a
# pacing quality, not an emotion, and prompt_to_run_on_chunk now tags an
# urgent line by what's actually being felt (usually "tense" or "fearful")
# instead. "weary" was added after real script output showed it as the
# single most broadly-shared register in the test book (13 distinct
# speakers) with no existing tag covering it -- "despairing" implies
# hopelessness, not plain exhaustion, a genuinely different thing. A second
# round added amused, awe, surprised, and sensual -- none of which the test
# book (a war/survival narrative) would ever surface, but comedy,
# fantasy/mystery discovery beats, plot twists, and romance respectively
# all need one. Speed is capped at "slightly fast" -- plain "fast" was
# tried (fearful, joyful, triumphant, surprised originally used it) and
# never sounded natural by ear, confirmed across multiple real generations.
BASE_EMOTION_PARAMS = {
    "neutral":      ("calm", "neutral", "slightly slow"),
    "furious":      ("furious", "angry", "slightly fast"),
    "fearful":      ("fearful", "frightened", "slightly fast"),
    "tense":        ("tense", "anxious", "medium"),
    "sad":          ("sorrowful", "sad", "slow"),
    "despairing":   ("despairing", "hopeless", "slow"),
    "tender":       ("tender", "gentle", "slow"),
    "joyful":       ("cheerful", "lively", "slightly fast"),
    "triumphant":   ("triumphant", "exultant", "slightly fast"),
    "pensive":      ("pensive", "thoughtful", "slightly slow"),
    "contemptuous": ("contemptuous", "scornful", "medium"),
    "weary":        ("weary", "exhausted", "slow"),
    "amused":       ("amused", "playful", "slightly fast"),
    "awe":          ("awestruck", "amazed", "slightly slow"),
    "surprised":    ("surprised", "startled", "slightly fast"),
    "sensual":      ("sensual", "intimate", "slow"),
}


def default_pitch(age_bucket: str, sex: str) -> str:
    return PITCH_DEFAULTS[age_bucket].get(sex, PITCH_DEFAULTS[age_bucket]["unknown"])


def _pitch_phrase(pitch: str) -> str:
    return pitch.replace("_", " ") + " pitch"


def _age_bucket_phrase(age_bucket: str) -> str:
    return age_bucket.replace("_", " ")


def _article(word: str) -> str:
    """"A" or "An" -- our controlled vocabularies are small and fully known,
    so a plain vowel-letter check is safe here; none of the known words are
    irregular exceptions (e.g. "university").
    """
    return "An" if word[0].lower() in "aeiou" else "A"


def build_voice_design_instruct(
    sex: str,
    age_bucket: str,
    age_number: int,
    pitch: str,
    characteristics: List[str],
    is_human: bool = True,
    vocal_trait: str = None,
) -> str:
    """Assemble the acoustic-identity instruct for stage 5 (`design_voice`).

    Pure Section I: register + timbre/texture + the demographic anchor.
    No emotion, no speed, no use-case -- see module docstring for why. One
    call per character, reused as the clone reference for every emotion at
    stage 6.

    `vocal_trait` is an optional trailing clause for a permanent articulation
    quirk (a lisp, a rasp, a stammer) -- distinct from `characteristics`
    (tonal texture: resonant/husky/deep/...) in that it's about *how* the
    character speaks, not what their voice is made of. Added to pull apart
    characters whose demographic fields collapsed onto very similar
    CAMPPlus embeddings despite different characteristics words (see
    PROJECT_PLAN.md's cast-similarity validation pass) -- untested whether
    VoiceDesign renders this reliably: an earlier attempt at out-of-
    vocabulary acoustic descriptors for non-human characters found the
    effect "washed out" (TTS_SETUP.md), though that predates this schema.
    Confirm any character it's used on actually pulls apart in CAMPPlus
    space before relying on it.
    """
    if age_bucket not in AGE_BUCKETS:
        raise ValueError(f"Unknown age_bucket {age_bucket!r}; expected one of {AGE_BUCKETS}")
    if pitch not in PITCH_VALUES:
        raise ValueError(f"Unknown pitch {pitch!r}; expected one of {PITCH_VALUES}")

    vocab = CHARACTERISTICS_VOCAB if is_human else NON_HUMAN_CHARACTERISTICS_VOCAB
    if any(c not in vocab for c in characteristics):
        raise ValueError(f"characteristics {characteristics!r} must all be from {vocab!r} (is_human={is_human})")

    characteristics_phrase = " and ".join(characteristics)
    sex_word = sex if sex in ("male", "female") else "neutral"

    if is_human and sex in REGISTER_MAP:
        register = REGISTER_MAP[sex][pitch]
        # sex_word prepended before the register term (not just the
        # trailing "... voice" clause) -- found live: generic_middleage_
        # female_2 rendered male-range F0 across 11 seeds/characteristics/
        # ages tried, all with "soprano" leading the sentence and "female"
        # only appearing mid-sentence; manually moving "female" to the very
        # front ("A female soprano, ...") fixed it on the first try. Model
        # apparently weights early words more heavily for gender than a
        # register term alone conveys, at least for this demographic
        # region -- register-leading otherwise stays in place since
        # VOICE_REFERENCE.md's own ablation found it beats every other
        # strategy tested.
        sentence = (
            f"{_article(sex_word)} {sex_word} {register}, {characteristics_phrase} {_age_bucket_phrase(age_bucket)} {sex_word} voice, "
            f"age {age_number} years old, {_pitch_phrase(pitch)}."
        )
    else:
        sentence = (
            f"{_article(characteristics[0])} {characteristics_phrase} {_age_bucket_phrase(age_bucket)} {sex_word} voice, "
            f"age {age_number} years old, {_pitch_phrase(pitch)}."
        )
    return f"{sentence} {vocal_trait}" if vocal_trait else sentence


def build_delivery_instruct(emotion: str) -> str:
    """Assemble the per-line delivery instruct for stage 6 (`tts.synthesize`),
    layered on the cloned identity from stage 5. Pure Section II/III:
    emotion + pacing, nothing acoustic -- the voice's timbre is already
    fixed by the clone source, so repeating it here would be exactly the
    Section I/II mixing VOICE_REFERENCE.md warns against.

    Superseded for actual generation: confirmed by ear, across many real
    book lines with varied instructs, that voice_clone's `instruct` has no
    audible effect at all -- and QWEN3_TTS_REFERENCE.md (the vendored copy
    of Qwen's own announcement, a far more authoritative source than
    VOICE_REFERENCE.md) confirms this in its model table: Instruction
    Control is blank for the Base model at every size. Kept only for
    reference; do not build new generation on this function.
    """
    if emotion not in BASE_EMOTION_PARAMS:
        raise ValueError(f"Unknown emotion {emotion!r}; expected one of {list(BASE_EMOTION_PARAMS)}")
    emotion1, emotion2, speed = BASE_EMOTION_PARAMS[emotion]
    return f"Speak in {_article(emotion1).lower()} {emotion1}, {emotion2} manner, at a {speed} pace."


# -- 12-field schema (QWEN3_TTS_REFERENCE.md) -------------------------------
#
# Replaces the Section-I/II split above for actual generation. That split
# was built on VOICE_REFERENCE.md, a third-party-compiled doc whose central
# rule -- "never mix acoustic and behavioral descriptors" -- turns out to
# contradict Qwen's own official examples, which combine both in one
# newline-separated `key: value` block:
#   gender, pitch, speed, volume, age, clarity, fluency, accent, texture,
#   emotion, tone, personality
# every real high-quality example on the page uses this shape, mixing
# texture/pitch (acoustic) with emotion/tone (behavioral) freely. Age is
# always a band phrase ("Young adult.", "Middle-aged adult.") in every real
# example, never a precise number -- unlike this module's old age_number-in-
# the-sentence approach.
#
# One design call per (character, emotion) again, like the original
# 115-clip plan, since Base+clone's `instruct` is confirmed inert (see
# build_delivery_instruct docstring) -- VoiceDesign's own `instruct` is the
# only lever actually confirmed to respond to text at all. Text per emotion
# should itself read as that emotion (see emotion_reference_texts.json) --
# forcing a mismatched instruct onto emotionally-neutral reference text was
# a likely contributor to instability in the original attempt.

AGE_BAND_PHRASES = {
    "child": "Child.",
    "teenager": "Teenager.",
    "young_adult": "Young adult.",
    "middle_aged": "Middle-aged adult.",
    "senior": "Senior adult.",
}

DEFAULT_ACCENT = "British English."
DEFAULT_CLARITY = "Highly articulate and distinct pronunciation."
DEFAULT_FLUENCY = "Very fluent speech with no hesitations."

# (speed, volume, emotion, tone) per tag -- the behavioral half of the
# schema. Same 16-tag taxonomy as BASE_EMOTION_PARAMS; expanded from that
# table's (adjective1, adjective2, speed) triple into the schema's four
# separate fields.
EMOTION_SCHEMA_FIELDS = {
    "neutral":      {"speed": "Steady, even pace.", "volume": "Normal conversational volume.", "emotion": "Calm and neutral.", "tone": "Even and unremarkable."},
    "furious":      {"speed": "Fast, clipped delivery.", "volume": "Loud, projecting.", "emotion": "Furious and enraged.", "tone": "Harsh and accusatory."},
    "fearful":      {"speed": "Quick, uneven pace.", "volume": "Hushed but urgent.", "emotion": "Fearful and frightened.", "tone": "Trembling and anxious."},
    "tense":        {"speed": "Controlled, deliberate pace.", "volume": "Low and restrained.", "emotion": "Tense and anxious.", "tone": "Guarded and alert."},
    "sad":          {"speed": "Slow pace.", "volume": "Soft.", "emotion": "Sorrowful and grieving.", "tone": "Heavy and mournful."},
    "despairing":   {"speed": "Slow, dragging pace.", "volume": "Soft and flat.", "emotion": "Despairing and hopeless.", "tone": "Defeated and hollow."},
    "tender":       {"speed": "Slow, gentle pace.", "volume": "Soft and intimate.", "emotion": "Tender and affectionate.", "tone": "Warm and soothing."},
    "joyful":       {"speed": "Fast, lively pace.", "volume": "Bright and energetic.", "emotion": "Joyful and delighted.", "tone": "Buoyant and exuberant."},
    "triumphant":   {"speed": "Fast, driving pace.", "volume": "Loud and exultant.", "emotion": "Triumphant and exultant.", "tone": "Proud and victorious."},
    "pensive":      {"speed": "Slow, unhurried pace.", "volume": "Quiet and contemplative.", "emotion": "Pensive and thoughtful.", "tone": "Reflective and musing."},
    "contemptuous": {"speed": "Measured, deliberate pace.", "volume": "Normal but cutting.", "emotion": "Contemptuous and scornful.", "tone": "Sneering and dismissive."},
    "weary":        {"speed": "Slow, dragging pace.", "volume": "Soft and flat.", "emotion": "Weary and exhausted.", "tone": "Drained and resigned."},
    "amused":       {"speed": "Light, quick pace.", "volume": "Normal and bright.", "emotion": "Amused and playful.", "tone": "Teasing and light-hearted."},
    "awe":          {"speed": "Slow pace, with pauses.", "volume": "Soft and hushed.", "emotion": "Awestruck and amazed.", "tone": "Wondering and reverent."},
    "surprised":    {"speed": "Quick, abrupt pace.", "volume": "Sudden and raised.", "emotion": "Surprised and startled.", "tone": "Sharp and incredulous."},
    "sensual":      {"speed": "Slow, unhurried pace.", "volume": "Soft and intimate.", "emotion": "Sensual and intimate.", "tone": "Low and inviting."},
}


def build_schema_instruct(
    sex: str,
    age_bucket: str,
    pitch: str,
    characteristics: List[str],
    personality: str,
    emotion: str,
    is_human: bool = True,
    accent: str = DEFAULT_ACCENT,
) -> str:
    """Assemble the real 12-field `key: value` VoiceDesign instruct (see
    module-level comment above) for one character + emotion. Combines
    acoustic identity (gender/pitch/age/texture) and behavioral direction
    (speed/volume/emotion/tone) in one block, deliberately -- that's what
    every real example in QWEN3_TTS_REFERENCE.md does.

    `personality` is a short fixed phrase for the character (not yet an
    enrichment field -- hand-authored per character for now, see
    PROJECT_PLAN.md Open Decisions).
    """
    if age_bucket not in AGE_BUCKETS:
        raise ValueError(f"Unknown age_bucket {age_bucket!r}; expected one of {AGE_BUCKETS}")
    if pitch not in PITCH_VALUES:
        raise ValueError(f"Unknown pitch {pitch!r}; expected one of {PITCH_VALUES}")
    if emotion not in EMOTION_SCHEMA_FIELDS:
        raise ValueError(f"Unknown emotion {emotion!r}; expected one of {list(EMOTION_SCHEMA_FIELDS)}")

    vocab = CHARACTERISTICS_VOCAB if is_human else NON_HUMAN_CHARACTERISTICS_VOCAB
    if any(c not in vocab for c in characteristics):
        raise ValueError(f"characteristics {characteristics!r} must all be from {vocab!r} (is_human={is_human})")

    sex_word = sex if sex in ("male", "female") else "neutral"
    pitch_level = pitch.replace("_", " ").capitalize()
    texture = " and ".join(characteristics).capitalize() + "."
    behavior = EMOTION_SCHEMA_FIELDS[emotion]

    fields = {
        "gender": f"{sex_word.capitalize()}.",
        "pitch": f"{pitch_level} {sex_word} pitch, generally stable.",
        "speed": behavior["speed"],
        "volume": behavior["volume"],
        "age": AGE_BAND_PHRASES[age_bucket],
        "clarity": DEFAULT_CLARITY,
        "fluency": DEFAULT_FLUENCY,
        "accent": accent,
        "texture": texture,
        "emotion": behavior["emotion"],
        "tone": behavior["tone"],
        "personality": personality,
    }
    return "\n".join(f"{k}: {v}" for k, v in fields.items())
