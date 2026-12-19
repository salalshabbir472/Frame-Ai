"""
autodub_models.py - the data shapes of the auto-dub feature (pure Python, NO Gemini / ffmpeg calls).

Every JSON that comes back from Gemini is validated here before it can reach the master JSON.
An invalid item is dropped and counted (never repaired by guessing); a response where most items are
invalid raises ResponseInvalid so the caller can ask again.

Conventions
  * all times are seconds (float), relative to the START OF THE VIDEO in the master JSON
  * original text is never overwritten: `original_text` and `translated_text` are separate fields
  * confidence policy (configurable): >= auto -> automatic, >= review -> show for review, else unresolved
"""
from __future__ import annotations

import difflib
import re
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

SCHEMA_VERSION = 1
UNKNOWN, OFF_SCREEN, ON_SCREEN = "UNKNOWN", "OFF_SCREEN", "ON_SCREEN"

THRESH_AUTO = 0.90      # 0.90-1.00 automatic mapping
THRESH_REVIEW = 0.70    # 0.70-0.89 shown for review, below stays unresolved


class ResponseInvalid(ValueError):
    """Gemini answered, but most of the answer does not fit the schema."""


def _num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _clip01(v):
    v = _num(v, 0.0)
    return max(0.0, min(1.0, v))


# --------------------------------------------------------------------------- #
# audio analysis
# --------------------------------------------------------------------------- #
class RawSegment(BaseModel):
    """One item of Gemini's diarized transcript, times relative to the audio chunk it heard."""
    start: float
    end: float
    speaker_id: str = "Speaker_00"
    text: str = ""
    emotion: str = "neutral"
    confidence: float = 0.8
    kind: Literal["speech", "non_speech"] = "speech"

    @field_validator("start", "end", mode="before")
    @classmethod
    def _t(cls, v):
        n = _num(v)
        if n is None:
            raise ValueError("time is not a number")
        return n

    @field_validator("confidence", mode="before")
    @classmethod
    def _c(cls, v):
        return _clip01(v)

    @field_validator("speaker_id", mode="before")
    @classmethod
    def _s(cls, v):
        return norm_speaker(v)

    @field_validator("emotion", mode="before")
    @classmethod
    def _e(cls, v):
        return (str(v).strip().lower() or "neutral")[:40] if v else "neutral"

    @field_validator("text", mode="before")
    @classmethod
    def _x(cls, v):
        return str(v or "").strip()

    @field_validator("kind", mode="before")
    @classmethod
    def _k(cls, v):
        v = str(v or "speech").strip().lower().replace("-", "_").replace(" ", "_")
        return "non_speech" if v.startswith("non") else "speech"

    @model_validator(mode="after")
    def _order(self):
        if self.end <= self.start:
            raise ValueError("end must be after start")
        if self.kind == "speech" and not self.text:
            raise ValueError("speech segment without text")
        return self


class SpeakerInfo(BaseModel):
    speaker_id: str
    gender: str = "unknown"
    age_group: str = "unknown"
    voice_description: str = ""
    role: str = "unknown"

    @field_validator("speaker_id", mode="before")
    @classmethod
    def _s(cls, v):
        return norm_speaker(v)

    @field_validator("gender", mode="before")
    @classmethod
    def _g(cls, v):      # an unexpected word from the model becomes "unknown"; it must never drop the whole speaker
        v = str(v or "unknown").strip().lower()
        return v if v in ("male", "female") else "unknown"

    @field_validator("age_group", mode="before")
    @classmethod
    def _a(cls, v):
        v = str(v or "unknown").strip().lower()
        return v if v in ("child", "young", "adult", "elderly") else "unknown"

    @field_validator("role", mode="before")
    @classmethod
    def _r(cls, v):
        v = str(v or "unknown").strip().lower()
        return v if v in ("character", "narrator") else "unknown"

    @field_validator("voice_description", mode="before")
    @classmethod
    def _d(cls, v):
        return str(v or "").strip()[:200]


def norm_speaker(v) -> str:
    """'speaker 2' / 'Speaker_2' / 'SPEAKER-02' -> 'Speaker_02'. Anything else is kept as a clean token."""
    s = str(v or "").strip()
    m = re.fullmatch(r"(?i)speaker[\s_\-]*0*(\d+)", s)
    if m:
        return f"Speaker_{int(m.group(1)):02d}"
    return re.sub(r"\s+", "_", s)[:40] or "Speaker_00"


def validate_items(items, model, what, min_ok=0.5):
    """Validate a list of dicts. Invalid items are dropped; if fewer than `min_ok` of them survive -> ResponseInvalid."""
    if not isinstance(items, list):
        raise ResponseInvalid(f"{what}: expected a list, got {type(items).__name__}")
    ok, bad = [], []
    for it in items:
        try:
            ok.append(model.model_validate(it))
        except (ValidationError, TypeError, ValueError) as e:
            bad.append(str(e).splitlines()[0][:120])
    if items and len(ok) < len(items) * min_ok:
        raise ResponseInvalid(f"{what}: only {len(ok)}/{len(items)} items valid ({bad[:3]})")
    return ok, bad


# --------------------------------------------------------------------------- #
# vision analysis
# --------------------------------------------------------------------------- #
class VisualVerdict(BaseModel):
    speaker_id: str
    presence: Literal["on_screen", "off_screen", "narration", "unknown"] = "unknown"
    appearance: str = ""
    confidence: float = 0.0
    evidence: list[str] = Field(default_factory=list)

    @field_validator("speaker_id", mode="before")
    @classmethod
    def _s(cls, v):
        return norm_speaker(v)

    @field_validator("presence", mode="before")
    @classmethod
    def _p(cls, v):
        v = str(v or "unknown").strip().lower().replace("-", "_").replace(" ", "_")
        return v if v in ("on_screen", "off_screen", "narration") else "unknown"

    @field_validator("confidence", mode="before")
    @classmethod
    def _c(cls, v):
        return _clip01(v)

    @field_validator("evidence", mode="before")
    @classmethod
    def _ev(cls, v):
        if isinstance(v, str):
            v = [v]
        return [str(x)[:200] for x in (v or [])][:6]


def mapping_status(conf: float, auto=THRESH_AUTO, review=THRESH_REVIEW) -> str:
    return "auto" if conf >= auto else "review" if conf >= review else "unresolved"


# --------------------------------------------------------------------------- #
# overlap / timeline helpers
# --------------------------------------------------------------------------- #
def overlap(a0, a1, b0, b1) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def silent_fraction(start, end, silences) -> float:
    """Share of [start, end] that lies inside detected silence (used to catch dialogue the model invented)."""
    span = end - start
    if span <= 0:
        return 1.0
    return min(1.0, sum(overlap(start, end, s, e) for s, e in silences) / span)


def plan_chunks(total, silences, target=300.0, window=40.0, min_len=60.0):
    """Cut [0,total] into ~`target` second chunks, each cut at the middle of the nearest silence
    (+-window seconds) so a word is never split in half. A hard cut is used only when there is no pause."""
    if total <= target * 1.25:
        return [(0.0, total)]
    mids = [(s + e) / 2 for s, e in silences]
    cuts, at = [], 0.0
    while total - at > target * 1.25:
        goal = at + target
        near = [m for m in mids if abs(m - goal) <= window and m - at >= min_len]
        cut = min(near, key=lambda m: abs(m - goal)) if near else goal
        cuts.append(cut)
        at = cut
    edges = [0.0] + cuts + [total]
    return list(zip(edges, edges[1:]))


def sim(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()
