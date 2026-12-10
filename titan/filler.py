"""Candor filler: "I'll be straight with you", "to be honest", "frankly", "I'll level with you".

Rodrigo, 2026-12-10: "our engine is still talking and saying things like: I'll be straight with you, why have we not eliminated
this way of communication already?" Only the single word "honestly" was banned (compose.DIRECT_RE); every other way of announcing
that we are about to be honest got through, and the offer writer and the 1031 broker replies never ran the wording checks at all.

Two layers, used everywhere Charles writes to someone outside:
- `filler_problems(body)` rejects a draft so the writer tries again (first emails, rewrites, replies, follow-ups, offers, 1031).
- `strip_filler(body)` deletes the phrase when it is a detachable lead-in ("I'll be straight with you: the numbers..." becomes
  "The numbers..."). It runs on every drafted email and once more inside GmailClient.send, so nothing of this shape leaves.
"""
from __future__ import annotations

import re

_HONEST = (r"(?:straight|stright|honest|upfront|up front|up-front|frank|transparent|candid|direct|straightforward|"
           r"blunt|real|clear)")
# The phrase family, wherever it stands (used to reject drafts).
FILLER_RE = re.compile(
    r"\b(?:I'?ll|I will|I want to|I wanted to|I'?d like to|let me|I'?m going to|I'?m gonna|I have to|I need to|I must|I'?ll just|"
    r"we'?ll|we will|we want to|we wanted to|we'?d like to|let us|let'?s)\s+(?:just\s+|also\s+)?be\s+(?:very\s+|completely\s+|totally\s+|"
    r"100%\s+|really\s+)?" + _HONEST + r"\b(?:\s+with\s+you)?|"
    r"\b(?:I'?ll|I will|let me|I want to|I'?m going to)\s+level\s+with\s+you\b|"
    r"\b(?:to be|being)\s+(?:very\s+|completely\s+|totally\s+|perfectly\s+|100%\s+|fully\s+)?"
    r"(?:honest|frank|transparent|upfront|up front|candid|straight|blunt|real)\b(?:\s+with\s+you)?|"
    r"\b(?:quite\s+)?(?:honestly|frankly|candidly|truthfully|transparently)\b|"
    r"\bin all honesty\b|\btruth be told\b|\bthe truth is\b|\b(?:in |for )?full transparency\b|\bstraight up\b|"
    r"\b(?:I'?m )?not (?:going to|gonna) lie\b|\bI won'?t lie\b|\bno beating around the bush\b|\bcards on the table\b|"
    r"\bI'?ll cut to the chase\b|\bcutting to the chase\b",
    re.I)

# A detachable lead-in: the phrase, then a comma / colon / dash / period, or "that" (+ optional "here" / "on this").
_LEAD = re.compile(
    r"(?:^|(?<=[.!?]\s)|(?<=\n))[ \t]*(?:(?:and|but|so)\s+)?(?P<p>" + FILLER_RE.pattern + r")(?:\s+(?:here|on this(?: one)?|about this))?"
    r"(?:\s*[,:;—–-]+\s*|\s*[.!]\s+|\s+that\s+)",
    re.I)
# The adverb inside a sentence: "the numbers honestly don't work" -> "the numbers don't work".
_INLINE = re.compile(r",?\s+\b(?:quite\s+)?(?:honestly|frankly|candidly|truthfully)\b,?(?=\s)", re.I)


def filler_problems(body: str) -> list[str]:
    m = FILLER_RE.search((body or "").split("\n\nBest")[0])
    if not m:
        return []
    return [f"candor filler ('{m.group(0)}'). Rodrigo 2026-12-10: never announce that we are being straight / honest / frank / "
            "transparent with them; just say the thing"]


def strip_filler(body: str) -> str:
    """Delete detachable candor lead-ins and the inline adverb; capitalize what is left. The signature is left alone."""
    if not body or not FILLER_RE.search(body):
        return body
    sig_at = body.find("\n\nBest")
    main, sig = (body[:sig_at], body[sig_at:]) if sig_at >= 0 else (body, "")
    for _ in range(4):
        new = _LEAD.sub(lambda m: " " if m.group(0)[:1] in " \t" else "", main)
        new = _INLINE.sub("", new)
        if new == main:
            break
        main = new
    # capitalize a sentence start the removal exposed
    main = re.sub(r"(^|[.!?]\s+|\n)([a-z])", lambda m: m.group(1) + m.group(2).upper(), main)
    main = re.sub(r"[ \t]{2,}", " ", main)
    return main + sig
