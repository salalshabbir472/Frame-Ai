"""
dub_lang.py - language + writing-script rules shared by both dubbing paths (pure Python, NO network).

The prompts ask for the native script; wrong_script() checks the reply, so Roman Urdu or Devanagari
can never be stored or spoken as "Urdu".
"""
from __future__ import annotations

import re

NAMES = dict(ur="Urdu", hi="Hindi", en="English", ar="Arabic", es="Spanish", fr="French", de="German",
             pt="Portuguese", id="Indonesian", bn="Bengali", ru="Russian", tr="Turkish", it="Italian",
             ja="Japanese", ko="Korean", zh="Chinese", fa="Persian", pa="Punjabi")

_ARABIC = ((0x0600, 0x06FF), (0x0750, 0x077F), (0x08A0, 0x08FF), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF))
_LATIN = ((0x0041, 0x024F), (0x1E00, 0x1EFF))
SCRIPTS = dict(ur=("Urdu (Arabic, Nastaliq) script", _ARABIC), ar=("Arabic script", _ARABIC),
               fa=("Persian (Arabic) script", _ARABIC), hi=("Devanagari script", ((0x0900, 0x097F),)),
               bn=("Bengali script", ((0x0980, 0x09FF),)), ru=("Cyrillic script", ((0x0400, 0x04FF),)),
               ja=("Japanese script", ((0x3040, 0x30FF), (0x4E00, 0x9FFF))),
               ko=("Hangul", ((0xAC00, 0xD7AF), (0x1100, 0x11FF))), zh=("Chinese characters", ((0x4E00, 0x9FFF),)),
               **{c: ("Latin script", _LATIN) for c in ("en", "es", "fr", "de", "pt", "id", "tr", "it")})

# added to the voice style so TTS does not have to guess the accent from the text alone
VOICE_STYLE = dict(ur="natural conversational Pakistani Urdu, clear pronunciation")
NO_STYLE = ("", "match the original speaker")      # TTS never hears the original, so this asks for nothing


def code_of(name: str) -> str:
    """'ur', 'Urdu', 'ur-PK', 'Urdu (Pakistan)' -> 'ur'; an unknown language -> ''."""
    for word in re.findall(r"[a-z]+", str(name or "").lower()):
        if word in NAMES:
            return word
        for k, v in NAMES.items():
            if word == v.lower():
                return k
    return ""


def script_rule(lang: str) -> str:
    """One prompt sentence that pins the writing script of `lang`."""
    c = code_of(lang)
    if c not in SCRIPTS:
        return "Write every language in its own native script, never romanized."
    rule = f"Write {NAMES[c]} in {SCRIPTS[c][0]} only, never romanized or in another language's script."
    if c == "ur":
        rule += (" Never Roman Urdu and never Devanagari. English words that the speaker really says in English "
                 "may stay in English letters.")
    return rule


def _count(text, ranges):
    """(words that contain a native letter, words that contain any letter)"""
    words = [w for w in text.split() if any(ch.isalpha() for ch in w)]
    return sum(any(a <= ord(ch) <= b for ch in w for a, b in ranges) for w in words), len(words)


def wrong_script(lines, lang: str, per_line=True) -> str:
    """'' when the lines are written in the script of `lang`, else the reason. Counted in words, so long English
    terms inside an Urdu sentence are fine. per_line also rejects a sentence (3+ words) with no native word at all;
    transcripts pass False, because a speaker may really say a whole sentence in English."""
    c = code_of(lang)
    if c not in SCRIPTS:
        return ""
    label, ranges = SCRIPTS[c]
    hit = total = 0
    for t in lines:
        h, n = _count(t, ranges)
        hit, total = hit + h, total + n
        if per_line and not h and n >= 3:
            return f"not in {label}: {t[:60]!r}"
    return f"only {hit}/{total} words are in {label}" if total >= 3 and hit < total * 0.35 else ""


def voice_style(style: str, lang: str) -> str:
    s = (style or "").strip()
    s = "" if s.lower() in NO_STYLE else s
    return "; ".join(x for x in (VOICE_STYLE.get(code_of(lang), ""), s) if x)


def one_model(models, work, exhausted):
    """Run work(model) with ONE TTS model for the whole video. If that model is out of quota or unavailable,
    start the video again with the next one, so the voice never changes in the middle."""
    last = None
    for m in models:
        try:
            return work(m)
        except exhausted as e:
            last = e
        except RuntimeError as e:
            if "no usable keys/models" not in str(e):
                raise
            last = e
    raise last
