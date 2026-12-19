"""
autodub_voices.py - one persistent voice per character (pure Python, NO network).

Rules
  * a character gets ONE voice for the whole video; it is chosen once, saved in voices.json and never re-rolled
  * choice is deterministic (no randomness): same input -> same voices
  * unused voices are preferred, so two characters sound different while the catalog lasts
  * the user can pin any voice (voice_map / edits.json); a pinned voice is never replaced by the automatic choice

The names below are Gemini's documented prebuilt voices; gender / trait are best-effort metadata taken from
Google's voice list and are only used to pick a *sensible* voice. Whether a voice supports your target language
is decided by the TTS model, not here: listen to a sample (see README) before a long job.
Override the whole catalog with env AUTODUB_VOICES = '{"Kore": ["female", "firm"], ...}'.
"""
from __future__ import annotations

import json
import os

_DEFAULT = {
    # name: (gender, trait)
    "Zephyr": ("female", "bright"), "Kore": ("female", "firm"), "Leda": ("female", "youthful"),
    "Aoede": ("female", "breezy"), "Callirrhoe": ("female", "easy-going"), "Autonoe": ("female", "bright"),
    "Despina": ("female", "smooth"), "Erinome": ("female", "clear"), "Laomedeia": ("female", "upbeat"),
    "Achernar": ("female", "soft"), "Gacrux": ("female", "mature"), "Pulcherrima": ("female", "forward"),
    "Vindemiatrix": ("female", "gentle"), "Sulafat": ("female", "warm"),
    "Puck": ("male", "upbeat"), "Charon": ("male", "informative"), "Fenrir": ("male", "excitable"),
    "Orus": ("male", "firm"), "Enceladus": ("male", "breathy"), "Iapetus": ("male", "clear"),
    "Umbriel": ("male", "easy-going"), "Algieba": ("male", "smooth"), "Algenib": ("male", "gravelly"),
    "Rasalgethi": ("male", "informative"), "Alnilam": ("male", "firm"), "Schedar": ("male", "even"),
    "Achird": ("male", "friendly"), "Zubenelgenubi": ("male", "casual"), "Sadachbia": ("male", "lively"),
    "Sadaltager": ("male", "knowledgeable"),
}

# which traits suit which age group, best first
_AGE_TRAITS = {
    "child": ["youthful", "lively", "bright", "upbeat", "breezy"],
    "young": ["youthful", "upbeat", "lively", "bright", "casual", "breezy", "easy-going"],
    "adult": ["clear", "firm", "friendly", "smooth", "warm", "even", "informative", "knowledgeable"],
    "elderly": ["mature", "gravelly", "gentle", "soft", "breathy", "knowledgeable"],
    "unknown": [],
}
_NARRATOR_TRAITS = ["informative", "knowledgeable", "even", "clear", "smooth", "warm"]


def catalog() -> dict:
    raw = os.environ.get("AUTODUB_VOICES", "").strip()
    if raw:
        data = json.loads(raw)
        return {k: (str(v[0]).lower(), str(v[1]).lower()) for k, v in data.items()}
    return dict(_DEFAULT)


def _rank(name, trait, wanted):
    return wanted.index(trait) if trait in wanted else len(wanted)


def choose_voice(profile: dict, used: list, cat: dict | None = None) -> str:
    """profile: {gender, age_group, role}. `used`: voices already given to other characters."""
    cat = cat or catalog()
    gender, age, role = profile.get("gender", "unknown"), profile.get("age_group", "unknown"), profile.get("role")
    names = sorted(cat)
    pool = [n for n in names if cat[n][0] == gender] if gender in ("male", "female") else names
    pool = pool or names
    wanted = _NARRATOR_TRAITS if role == "narrator" else _AGE_TRAITS.get(age, [])
    # unused first, then best trait match, then name (stable)
    return sorted(pool, key=lambda n: (n in used, _rank(n, cat[n][1], wanted), n))[0]


def assign_voices(characters: list, pinned: dict | None = None, saved: dict | None = None, cat: dict | None = None) -> dict:
    """characters: [{character_id, gender, age_group, role, speech_seconds}] -> {character_id: voice_name}.
    Order of precedence: pinned (user) > saved (an earlier run) > automatic choice. Talkative characters choose first."""
    cat = cat or catalog()
    pinned, saved = dict(pinned or {}), dict(saved or {})
    out = {}
    for c in characters:                       # pinned and saved voices are fixed first, so nobody else takes them
        cid = c["character_id"]
        v = pinned.get(cid) or saved.get(cid)
        if v:
            out[cid] = v
    for c in sorted(characters, key=lambda c: (-float(c.get("speech_seconds", 0)), c["character_id"])):
        cid = c["character_id"]
        if cid not in out:
            out[cid] = choose_voice(c, list(out.values()), cat)
    return out
