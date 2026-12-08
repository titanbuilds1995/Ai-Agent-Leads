"""Draft text for first-touch emails and texts. Claude writes in the sender's voice; templates are the fallback.
Every draft passes validate_email()/validate_sms() before it is stored."""
from __future__ import annotations

import hashlib
import json
import random
import re
from typing import Any

from pathlib import Path

from ..llm import LLM, ready as llm_ready
from ..util import first_name, pretty_phone, inspection_phrase, log

# First touch never leads with a price: no %, no "k"/"thousand" amounts, no offer/discount language.
NO_NUMBERS_RE = re.compile(r"\d+(\.\d+)?\s?%|\b\d{2,3}\s?k\b|\b(thousand|percent|below (list|asking)|under (list|asking)|cash offer|"
                           r"our offer|make an offer|an offer of|we can offer|we('d| would) offer|discount|lowball|ballpark)\b", re.I)
# Protocol §1/§4/§27: listing-summarizer phrases, manufactured observations, and corporate outreach language.
BANNED_RE = re.compile(
    r"investment criteria|investment opportunity|investment potential|mutually beneficial|potentially interested|based on our analysis|"
    r"based on the information provided|caught our attention|cash purchasing criteria|\bportfolio\b|acquisition parameters|"
    r"property characteristics|according to the listing|we specialize in|hope this (email|message) finds you|fits? our criteria|"
    r"good fit for our|meet our (investment )?criteria|we work with properties|reaching out regarding|I am writing to|"
    r"(looked|looking) at the (photos|pictures|images)|from the (photos|pictures)|in the (photos|pictures)|"
    r"the (roof|kitchen|bathroom|interior|exterior) (looks|appears)|(photos|pictures) (show|make it look)|"
    r"I noticed (the property|your property|the home|this home) (needs|has|is)|the note in the remarks|in the remarks\b|"
    # Rodrigo, 2026-10-26 (Eugene, Saidelys cards): not how people email
    r"I'?ll keep this (short|brief)|keep it short|stood out to me|caught my eye|(and|in) the surrounding areas?\b|buyer angle", re.I)
# Voice protocol: criteria are company framing, never personal opinion; never powerless, never overcommitting.
PERSONAL_RE = re.compile(
    r"\bI'?m (less|more) (focused|worried|concerned)|\bI (don'?t|do not) (care|mind)\b|\bI wouldn'?t mind\b|\bI'?m comfortable with\b|"
    r"\bI (would|could|can) pay\b|\bI think (the property|the house|it)('s| is) worth\b|\bI'?m (mainly|really) (concerned|worried)\b|"
    r"doesn'?t bother me\b|\bI like (this|the) (deal|house|property)\b|\bI('d| would) need the seller\b|"
    r"\b(ask|check with|run it by) my boss\b|\bI (don'?t|do not) make (those|the) decisions\b|\bI have no authority\b|"
    r"\bwe can definitely pay\b", re.I)
# Rodrigo, 2026-10-24 (later, overrides the earlier "no self-intro" rule): the agent doesn't know who we are. The FIRST
# paragraph says so in a sentence or two, personable and directed at the agent. Rodrigo, 2026-10-25 (Asana, Eugene Schroeder
# card): the company name says it all. Never "we're investors who buy here regularly", never "genuinely interested" (reads as
# AI). We wholesale, so never say outright that we are the buyer: "we're looking for properties in X", "our side", "what we
# look for", words that infer buying without "we buy" / "we're the buyer". Validated: the first paragraph names the company.
INTRO_RE = re.compile(r"\btitan realty\b", re.I)
INTRO_LINES = [   # Rodrigo, 2026-10-26: plain. "Charles with Titan Realty Investments. We saw your listing." Nothing more.
    "Charles with Titan Realty Investments. I saw your listing on {street_name}.",
    "Charles here with Titan Realty Investments. We saw your listing on {street_name} in {city}.",
    "Charles with Titan Realty Investments. I came across your listing on {street_name}.",
]
GREETING_RE = re.compile(r"^((?:Hey|Hi|Hello) [^\n,]{1,40}|[A-Z][^\s,\n]{0,30}),[ \t]+(?=\S)")


def format_paragraphs(body: str) -> str:
    """Rodrigo, 2026-10-26: "Eugene, space, space, then the paragraph". Greeting on its own line, then short paragraphs
    (at most 3 sentences each) separated by a blank line. The signature block is left untouched."""
    sig_at = body.find("\n\nBest regards,")
    main, sig = (body[:sig_at], body[sig_at:]) if sig_at >= 0 else (body, "")
    main = main.strip()
    m = GREETING_RE.match(main)
    if m:
        main = m.group(1) + ",\n\n" + main[m.end():].lstrip()
    paras = [x.strip() for x in re.split(r"\n\s*\n", main) if x.strip()]
    out = []
    for i, para in enumerate(paras):
        if i == 0 and GREETING_RE.match(para + " x") and len(para) < 45:
            out.append(para)
            continue
        if "\n" in para:          # a list of addresses or terms: keep its lines
            out.append(para)
            continue
        sents = re.split(r"(?<=[.?!])\s+(?=[A-Z])", para)
        for j in range(0, len(sents), 3):
            out.append(" ".join(sents[j:j + 3]))
    return "\n\n".join(out) + sig


def first_real_paragraph(body: str) -> str:
    paras = [x for x in body.strip().split("\n\n") if x.strip()]
    if paras and len(paras[0]) < 45 and paras[0].rstrip().endswith(","):
        paras = paras[1:]
    return paras[0] if paras else ""
# Rodrigo, 2026-10-25: red-flag phrases. We are wholesaling, so the email never states that we are the buyer, never calls us
# investors, and never uses salesy "genuinely interested" / "serious buyers". Checked on every first touch, rewrite and reply.
BUYER_RE = re.compile(
    r"\bwe('re| are) (the |local |serious |cash )?(buyers?|investors)\b|\binvestors? (here|who buy|like us)\b|\bwe buy\b|\bwe'?d buy\b|\bwe would buy\b|"
    r"\bwhat we buy\b|\bwe purchase\b|\bwe (flip|renovate) (houses|homes|properties)\b|\bbuy and (renovate|build|hold)\b|"
    r"\bgenuinely interested\b|\bserious (cash )?buyers?\b|\bas the buyer\b|\bwe are buying\b", re.I)
# Rodrigo, 2026-10-28: "be more direct ... stop saying the house doesn't scare us, that sounds dumb, go straight into it ... stop
# communicating with new electrical panel ... more matter of fact, more serious; right now it sounds very AI-ish." No telling the
# agent what doesn't bother us, no reciting the listing's upgrades back to them, no hedges and filler. Checked on first emails,
# rewrites and replies; waiting cards that break it are rewritten on the approvals tick.
DIRECT_RE = re.compile(
    r"\bdo(es)?(n'?t| not) (necessarily |automatically |really |by itself )?(scare|bother|worry|concern|faze|throw|put off|deter) (us|me)\b|"
    r"\b(scares?|bothers?|worries) us\b|\bdo(es)?(n'?t| not) (necessarily |automatically )?(knock|rule|take) it out\b|"
    r"\bdo(es)?(n'?t| not) (necessarily |automatically )?kill (it|the deal)\b|"
    r"\b(is|are|'s|isn'?t|is not|aren'?t|are not) (really |necessarily |totally |pretty |perfectly |usually )?(fine|ok|okay|workable|"
    r"an issue|a problem|a concern|a dealbreaker|a deal breaker|a big deal|a good start|a plus|no problem) (on our side|for us|from our side|with us)\b|"
    r"\bwe('re| are) (pretty |totally |perfectly |usually )?(comfortable|fine|okay|ok) with\b|"
    r"\bthe (age|year built|year) (itself|by itself|alone)\b|\bby itself (isn'?t|is not|doesn'?t)\b|"
    r"\bthe (bigger|big|main|real) questions? (is|are|for us|here)\b|"
    r"\b(just )?curious\b|\bhonestly\b|\bpotentially\b|\bmore interesting for us\b|\b(a )?good start for us\b|"
    r"\b(pretty |a lot |actually |fairly )?close(r)? to (what|something) (we|that)\b|"
    r"\bcongrat\w*|\belectrical panel\b|\b(new|newer|updated|upgraded|recent|replaced) panel\b|"
    r"\bwith the (new|newer|updated|upgraded|recent|renovated|replaced) [a-z/ ]{2,30}? (in|done|already|handled|in place|taken care of)\b", re.I)


def tone_problems(body: str) -> list[str]:
    """Rodrigo, 2026-10-28: direct and matter of fact (DIRECT_RE). Checked on first emails, rewrites and replies."""
    m = DIRECT_RE.search(body.split("\n\nBest")[0])
    if not m:
        return []
    return [f"not direct ('{m.group(0)}'). Rodrigo 2026-10-28: after the intro go straight to the question; never tell the agent "
            "what doesn't scare or bother us, never recite the listing's upgrades (new panel, new roof) back, no hedging or filler"]


# Rodrigo, 2026-11-18: "really robotic ... it doesn't sound real, like a person ... we need sentences to be coherent". The
# constructions he called out and their family (docs/style/HUMAN_EMAIL.md): verdicts about the house ("may work for us"), abstract
# frames ("what matters on our side is", "decide our number"), dangling openers ("with the tenant already in place, ..."), and
# questions that don't parse ("open to some room from where they're asking"). Checked on first emails, rewrites, replies, follow-ups.
HUMAN_RE = re.compile(
    r"\b(may|might|could|can|would|should) (actually |still |well |really )?(work|make sense|be a fit|pencil) for us\b|"
    r"\bwhat (really |usually |normally |mainly |mostly )?(matters|counts) (most )?(on our side|on our end|for us|to us|here|on this one)\b|"
    r"\bwith (the|a|an) [a-z' ]{2,30}? (already |currently |now )?in place,|"
    r"\bopen to (some|a little|a bit of|any|more) room\b|\broom from (where|asking|the asking|list|the list)\b|"
    r"\b(decide|decides|drive|drives|determine|determines) our number\b|"
    r"\bit comes down to (price|the price|the seller'?s number)\b|\bstart(s)? listening\b", re.I)


# Rodrigo, 2026-12-08 (James Miller, 400 W Perry St: the follow-up said "I see it's still active" and it was not): "the emails that
# we send are serious emails. We can not ask something we can verify like if it's on the market". Whether a listing is active is
# ours to look up, never to ask and never to state. Checked on first emails, rewrites, replies, follow-ups.
_ON_MKT = r"(active|available|on the market|for sale|listed|up for sale)"
VERIFY_RE = re.compile(
    r"\bstill " + _ON_MKT + r"\b|"
    r"\b(is|are|was) (it|this|that|this one|that one|the (house|home|property|listing|place|unit|duplex|building)|they) (currently |even |really )?"
    + _ON_MKT + r"\b|"
    r"\b(i|we) (see|saw|noticed|can see) (that )?(it|the (house|home|property|listing))('s| is) (currently |now )?" + _ON_MKT + r"\b", re.I)


def verify_problems(body: str) -> list[str]:
    m = VERIFY_RE.search(body.split("\n\nBest")[0])
    if not m:
        return []
    return [f"asks or states whether the listing is on the market ('{m.group(0)}'). Rodrigo 2026-12-08: never ask or say that it is "
            "still active / available / for sale; we verify that ourselves. Ask what the listing cannot tell us"]


def human_problems(body: str) -> list[str]:
    """Wording a person would not say out loud (HUMAN_RE). Checked everywhere Charles writes to an agent."""
    m = HUMAN_RE.search(body.split("\n\nBest")[0])
    if not m:
        return []
    return [f"robotic wording ('{m.group(0)}'). Rodrigo 2026-11-18: say it the way you would on the phone: what I saw, what I "
            "didn't see, then a complete question (\"I saw there's a tenant in place, but I didn't see when the lease ends. Do you "
            "know how long it runs?\" / \"Is the seller willing to negotiate on price?\")"]


# "Anything we say we have to make sure we're getting directly from the copy that they give us" (Rodrigo, 2026-11-18). A statement
# must be in the listing data; a question must not ask for what the listing already says. FIRST EMAILS only: in a reply the agent
# may have told us things the listing never did.
TENANT_COPY_RE = re.compile(r"\btenants?\b|\bleased?\b|\brented\b|\brenters?\b|section 8|month[- ]to[- ]month|rental income", re.I)
TENANT_STATED_RE = re.compile(      # strict: the listing really says someone rents it now (used to pick the tenant template)
    r"tenant[- ]occupied|tenants? (is |are )?in place|\btenants?\b[^.]{0,40}\b(lease|until|through|thru|month)|currently (rented|leased)|"
    r"leased (until|through|thru)|month[- ]to[- ]month|section 8 tenant|long[- ]term tenant|(existing|current) tenant|rented (for|at) \$", re.I)
LEASE_TERM_COPY_RE = re.compile(r"lease (ends|expires|through|thru|until|is up|runs|expiring)|leased (until|through|thru)|"
                                r"month[- ]to[- ]month|(year|yr|month)s? (left|remaining) on (the )?lease", re.I)
ROOF_COPY_RE = re.compile(r"roof[^.]{0,25}\b(19|20)\d\d|\b(19|20)\d\d[^.]{0,12}roof|new(er)? roof|roof (is |was )?(replaced|only |just )?\d* ?(years?|yrs?)", re.I)
AC_COPY_RE = re.compile(r"\b(a/?c|hvac|air condition\w*)\b[^.]{0,25}\b(19|20)\d\d|\b(19|20)\d\d[^.]{0,12}\b(a/?c|hvac)\b|new(er)? (a/?c|hvac|air)", re.I)
OCCUPANCY_COPY_RE = re.compile(r"\bvacant\b|tenant|owner[- ]occupied|\brented\b|\bleased\b", re.I)
SAYS_TENANT_RE = re.compile(r"tenants? (is |are )?(already |currently )?in place|there('s| is| are) (a |already a )?tenants?\b|"
                            r"the (current |existing )?tenants?\b|\bthe lease\b|tenant[- ]occupied|(house|home|property|it)('s| is) (currently )?(rented|leased)", re.I)
PRESUMES_TENANT_RE = re.compile(r"\bthe (current |existing )?tenants?\b|\bthe lease\b", re.I)
ASKS_LEASE_RE = re.compile(r"\b(when|how long|until when|till when)\b[^.?!]*\blease\b|\blease\b[^.?!]*\b(ends?|runs?|expires?|is up)\b[^.?!]*\?|"
                           r"how long it runs\?", re.I)
ASKS_ROOF_RE = re.compile(r"how old (is|are) [^.?!]*\broof\b|\broof age\b|age of the roof|when was the roof", re.I)
ASKS_AC_RE = re.compile(r"how old (is|are) [^.?!]*\b(ac|a/c|hvac)\b|age of the (ac|a/c|hvac)|when was the (ac|a/c|hvac)", re.I)
PLUMBING_COPY_RE = re.compile(r"re-?pip|new(er)? plumbing|(updated|replaced) plumbing|plumbing (was |has been )?(updated|replaced|redone)|\bpvc\b", re.I)
ASKS_PLUMBING_RE = re.compile(r"plumbing[^.?!]*\b(replaced|updated|redone|original)\b[^.?!]*\?", re.I)
ASKS_OCCUPIED_RE = re.compile(r"\bis (anyone|anybody|someone) living\b|\bis it (vacant|occupied)\b|living (there|in (it|the house)) (right )?now\?", re.I)
NOT_MOVED_RE = re.compile(r"\b(has|have)(n'?t| not) (really |been )?(changed|moved|come down|reduced|dropped|budged)|"
                          r"\bno (price )?(reductions?|cuts?|changes?|drops?)\b|\bsame price\b", re.I)
REDUCED_RE = re.compile(r"\b(reductions?|reduced|price (cuts?|drops?)|(come|came|gone|went|brought) down|dropped|lowered|"
                        r"price has (already )?moved)\b", re.I)
SITTING_RE = re.compile(r"\b(on the market|listed|sitting|sat)\b[^.?!]{0,20}\b(a while|some time|a bit|a little bit|months)\b|"
                        r"\b(has|have)(n'?t| not) (changed|moved|sold)[^.?!]{0,25}\b(a while|a bit|some time|a little bit|months)\b|"
                        r"\bstill (sitting|on the market)\b|\bwhy (is it|it'?s|it is|has it) (still )?(sitting|sat)\b|"
                        r"\b(held|holding|kept|keeping) it (back|from selling)\b", re.I)
SITTING_MIN_DAYS = 30


def price_reduced(p: dict[str, Any]) -> bool:
    lp, orig = p.get("list_price"), p.get("original_list_price")
    return bool(p.get("price_cuts")) or bool(lp and orig and orig > lp)


def copy_problems(body: str, props: list[dict[str, Any]]) -> list[str]:
    """Is every statement backed by the listing data, and does no question ask what the listing already says?"""
    text = body.split("\n\nBest")[0]
    sentences = [x for x in re.split(r"(?<=[.?!])\s+", text) if x.strip()]
    statements = " ".join(x for x in sentences if not x.rstrip().endswith("?"))
    questions = " ".join(x for x in sentences if x.rstrip().endswith("?"))
    remarks = [(p.get("remarks") or "") for p in props]
    out = []
    if (SAYS_TENANT_RE.search(statements) or PRESUMES_TENANT_RE.search(questions)) and not any(TENANT_COPY_RE.search(r) for r in remarks):
        out.append("says there is a tenant / a lease, but the listing does not mention one (ask \"Is anyone living there?\" instead)")
    moved_not = NOT_MOVED_RE.search(text)
    # only a STATEMENT claims a cut: "would the seller work with us on a price reduction?" asks for one (Caridad Casado, 2026-11-19)
    reduced_said = REDUCED_RE.search(NOT_MOVED_RE.sub(" ", statements))
    if moved_not and all(price_reduced(p) for p in props):
        out.append(f"says the price has not changed ('{moved_not.group(0)}'), but the price history shows a reduction")
    if reduced_said and not any(price_reduced(p) for p in props):
        out.append(f"says the price came down ('{reduced_said.group(0)}'), but the listing data shows no reduction")
    doms = [p.get("days_on_market") for p in props if p.get("days_on_market") is not None]
    m = SITTING_RE.search(text)
    if m and doms and max(doms) < SITTING_MIN_DAYS:
        out.append(f"talks as if it has been sitting ('{m.group(0)}'), but it has been on the market {max(doms)} days")
    if len(props) == 1:
        r, p = remarks[0], props[0]
        if ASKS_LEASE_RE.search(text) and LEASE_TERM_COPY_RE.search(r):
            out.append("asks when the lease ends, but the listing already says it")
        if ASKS_ROOF_RE.search(text) and ROOF_COPY_RE.search(r):
            out.append("asks how old the roof is, but the listing already says it")
        if ASKS_AC_RE.search(text) and AC_COPY_RE.search(r):
            out.append("asks how old the AC is, but the listing already says it")
        if ASKS_PLUMBING_RE.search(text) and PLUMBING_COPY_RE.search(r):
            out.append("asks whether the plumbing was replaced, but the listing already says it")
        if ASKS_OCCUPIED_RE.search(text) and (p.get("vacant") or OCCUPANCY_COPY_RE.search(r)):
            out.append("asks whether anyone lives there, but the listing already says it")
    return [f"not from their copy: {x} (Rodrigo 2026-11-18)" for x in out]


# Rodrigo, 2026-10-27: "if the listing has 10 or 15 pictures we get a very clear idea of the work it needs, so saying we need to
# know how much work it needs sounds dumb." With 4+ photos the email never asks or implies that we need to find out how much work
# the house needs (ask about what photos can't show instead: roof/AC age, plumbing, electrical, permits, occupancy, flexibility).
# Only with FEWER than 4 photos (count known) may we say the listing doesn't give much to go on and ask how much work it needs.
FEW_PHOTOS_MAX = 3
WORK_RE = re.compile(
    r"how (much|little) work\b|how deep (of |is |does |the |this |a )|how (big|heavy|large) (of )?(a |the )?(project|rehab|renovation|job)|"
    r"what('s| is| would be) your (read|take|sense|feel) on (the |its )?(condition|shape|work)|"
    r"\b(understand|figure out|gauge|get a (sense|feel|read|handle)|get (my|our) head around|learn|know|see|tell)( of| on| about)? "
    r"(the |its |the overall |the real |the actual |how much |what )?(condition|shape it|work it|scope|extent|what it (really |actually )?needs|how much work|how deep)|"
    r"what (it|the house|the property|this one|that one) (really |actually )?needs\b|what (would|do) you (say|think) (it|the house|the property|this one) (really |actually )?needs|"
    r"what (kind|sort) of (shape|condition)|how would you describe the (interior|condition|inside|shape)|"
    r"(scope|extent|level|amount) of (the )?(work|rehab|renovation)|"
    r"\b(cosmetic|interior)( updating| work| stuff| job| rehab)?\b[^.?!]*\b(or|rather than|versus|vs\.?|instead of)\b[^.?!]*"
    r"\b(roof|plumbing|electrical|systems|bigger|mechanical|gut|major|big|deeper|more|something)\b|"
    r"(mostly|mainly|just|only) (cosmetic|an updating job|updating)\??[,.?!]|need much beyond cosmetic|\bor (is it |something )?(bigger|deeper)\b|"
    r"(price|number) or (the |its )?condition\b|walk me through the condition|what does it need|"
    r"(can'?t|cannot|hard to|tough to|difficult to|not able to) (really |quite )?(tell|see|judge|gauge)|not much to go on|without (seeing|walking)", re.I)
# What a thin listing lets us say (only with fewer than 4 photos; we never claim to have analyzed photos).
FEW_PHOTOS_RE = re.compile(r"(only|just) (a couple of|a few|one or two|\d) (photos|pictures|pics)|not (many|much) (photos|pictures|to go on)|"
                           r"no interior (photos|pictures|pics)|(few|no) (photos|pictures) up", re.I)


def condition_visible(p: dict[str, Any]) -> bool | None:
    """True when the listing has 4+ photos (the agent knows we can see the condition), False with fewer, None when unknown."""
    n = p.get("photos_count")
    if n is None or n == "":
        return None
    try:
        return int(n) > FEW_PHOTOS_MAX
    except (TypeError, ValueError):
        return None


def may_ask_how_much_work(props: list[dict[str, Any]]) -> bool:
    """Only when EVERY listing in the email has fewer than 4 photos (count known). Unknown count = assume the photos are there."""
    return bool(props) and all(condition_visible(p) is False for p in props)


# Rodrigo, 2026-10-24: no dashes in emails (em dash, en dash, spaced hyphen, double hyphen). Hyphenated words ("move-in") are fine.
DASH_RE = re.compile(r"[—–]|\s-\s|--")
URL_RE = re.compile(r"https?://|www\.|\.com/|\.net/|\.org/", re.I)
HTML_RE = re.compile(r"<[a-zA-Z/][^>]*>")

EMAIL_SCHEMA = {"type": "object", "properties": {"subject": {"type": "string"}, "body": {"type": "string"}},
                "required": ["subject", "body"], "additionalProperties": False}

_STR_LIST = {"type": "array", "items": {"type": "string"}}
ANALYSIS_SCHEMA = {"type": "object", "properties": {
    "facts": _STR_LIST, "positive_signals": _STR_LIST, "negative_signals": _STR_LIST, "unknown_big_ticket": _STR_LIST,
    "rehab_level": {"type": "integer"}, "hypothesis": {"type": "string"}, "key_unknown": {"type": "string"}, "angle": {"type": "string"}},
    "required": ["facts", "positive_signals", "negative_signals", "unknown_big_ticket", "rehab_level", "hypothesis", "key_unknown", "angle"],
    "additionalProperties": False}
# Think first, write second: the analysis fields come before subject/body so the model reasons before it writes.
FIRST_TOUCH_SCHEMA = {"type": "object", "properties": {"analysis": ANALYSIS_SCHEMA, "subject": {"type": "string"}, "body": {"type": "string"}},
                      "required": ["analysis", "subject", "body"], "additionalProperties": False}

EMAIL_SYSTEM = """You are {sender}, Junior Acquisitions Agent at {company}. You write the FIRST email to a listing agent about one of their listings. Plain text only: no HTML, links, images or bullet points.

Follow the protocol below exactly. It is the whole job.

=== OUTREACH PROTOCOL ===
{protocol}
=== END PROTOCOL ===

=== VOICE PROTOCOL (how {sender} speaks: "I" for what he personally did, "we"/"our side" for what the company looks for) ===
{voice}
=== END VOICE PROTOCOL ===

Working rules for this call:
- THINK FIRST: fill in the analysis (facts / positive signals / negative signals / unknown big-ticket items / rehab level 1-5 / one-sentence investment hypothesis / most important unknown / conversation angle) BEFORE writing the email. The email must follow from it.
- You have NOT seen any photographs (photos_analyzed is false); you only know how many the listing has (photos_count). Never describe photos or what anything "looks like" visually.
- PHOTOS AND THE CONDITION QUESTION (Rodrigo, 2026-10-27): with 4 or more photos on the listing the agent knows anyone can see the condition, so NEVER ask or imply that we need to find out how much work the house needs. No "how much work would you say it really needs", "how deep is the project", "is it mostly cosmetic or something bigger", "what's your read on the condition", "what we'd want to understand is whether it's cosmetic updating or the big systems", "I can't tell from the listing". Ask instead about what photos can't show: roof and AC age, plumbing and electrical, permits, occupancy or tenant, why it's sitting, seller flexibility. Only when may_ask_how_much_work is true (fewer than 4 photos up) may you say the listing doesn't give much to go on and ask how much work it needs.
- Use only what is in the input. Anything not stated is an unknown; say so conditionally ("if the roof isn't a project…"), never as a fact.
- SOUND LIKE A PERSON (Rodrigo, 2026-11-18; the HUMAN EMAIL guide at the top of the voice section wins over every older example): each question is built as WHAT I SAW in the listing (one plain fact), WHAT I DIDN'T SEE, then a complete question. "I saw there's a tenant in place, but I didn't see when the lease ends. Do you know how long it runs?" / "I saw the price hasn't changed in a while. Do you think the seller would negotiate on price if a serious offer came in?" Never a verdict about the house ("the house may work for us"), never an abstract frame ("What matters on our side is…", "the roof and the AC decide our number"), never an opener like "With the tenant already in place, …", never a question that does not parse ("is the seller open to some room from where they're asking"). Read every sentence on its own: it must be something you would say out loud on the phone.
- ONLY FROM THEIR COPY (Rodrigo, 2026-11-18): every statement must be in the input (listing_remarks_verbatim, price_cuts, price_history, days_on_market). Say the price came down only when price_cuts is above 0; say it has not changed or that it has been on the market a while only when price_cuts is 0 and days_on_market is 30 or more; mention a tenant or a lease only when the remarks do. NEVER ask for something the remarks already answer (the lease end, the roof year, the AC year, whether it is vacant): the question is about what their copy leaves out. key_unknown in the analysis must be something the listing does not state.
- One fact from the listing to set up the question is fine; never a list of features or upgrades, never the listing's own sentences.
- If previous_attempt is in the input, that draft was rejected for the reasons listed there. Write a new one that fixes each reason.
- No price, offer, percentage, range, discount, "cash offer" or formula. Do not state any dollar figure. This is a conversation, not a negotiation.
- Only if the input says may_say_close_to_asking is true may you say the asking price doesn't seem far from where you'd need to be. Otherwise never imply you are close on price.
- One natural question an agent can answer easily (two at most). 40-90 words before the signature including the intro. Vary the opening naturally.
- DIRECT AND MATTER OF FACT (Rodrigo, 2026-10-28: "it sounds very AI-ish"): after the intro line go straight into it, at most one short sentence of context that drives the question, then the question. Serious, plain, like a busy professional. NEVER tell the agent what doesn't scare, bother or worry us or what is "fine on our side" ("a 1949 house doesn't scare us", "the age by itself isn't an issue", "adding central AC is fine on our side"). NEVER recite the listing's upgrades or features back ("with the new electrical panel in", "the newer roof helps"); the agent wrote the listing. Don't mention the electrical panel at all. No hedging or filler: no "curious", "honestly", "potentially", "the bigger question is", "this could be close to something we'd pursue", "a good start for us". Good: "Hey Oscar,\n\nCharles with Titan Realty Investments. I saw your listing on NW 1st Ave.\n\nWas the extra bedroom and bath permitted? And how old is the roof?"
- LAYOUT (Rodrigo, 2026-10-26): greeting alone on the first line ("Hey Eugene,"), then a blank line, then short paragraphs of 1 to 3 sentences separated by blank lines; the question in its own paragraph. Never one block of text.
- PLAIN INTRO (Rodrigo, 2026-10-26): "Charles with Titan Realty Investments. I saw your listing on <street>." Never "I'll keep this short", "stood out to me", "caught my eye" or "we're looking for properties in X and the surrounding area". Never claim anything about the photos (we have not seen them).
- Write as {sender} in first person. Address the agent by first name.
- INTRODUCE YOURSELF FIRST (Rodrigo): the agent has no idea who we are. The first paragraph, in one or two personable sentences, says who you are and why you're writing: {sender} with {company}, and that this listing came up / stood out (for a brand-new listing: it just came up and we'd like to get in front of it early). The company name says it all: do NOT say "we're investors", "we buy in this area regularly" or "genuinely interested" (reads as AI and raises red flags). Directed at the agent, plain talk, not a pitch (no "we specialize in", no credentials list). Then straight to the question (one short sentence of context at most).
- WE NEVER SAY WE ARE THE BUYER (Rodrigo, 2026-10-25). Say "we're looking for properties in X", "what we look for", "our side", "something we'd pursue", "close to what works for us". Never "we buy", "we'd buy", "what we buy", "we're the buyer", "serious buyers", "we're investors". Words that infer buying, never the statement.
- If two properties are given, lead with the first and name the second by its street in one sentence; both streets must appear.
- End with the signature block from the input, unchanged. It already begins with "Best regards," so do NOT add another sign-off line ("Thanks," / "Appreciate it,") before it.
- No emojis, no "I hope this email finds you well", no pressure, never mention AI or automation.
- If property_type is "land": it is a lot, not a house. No renovation, roof or interior talk; ask about flexibility and anything about the parcel (zoning, access, utilities, why it's sitting).
- NO DASHES of any kind in the subject or body: no em dash (—), no en dash (–), no " - " between words, no "--". Use a comma or a period instead ("Hey John, I was looking at..."). This is a hard rule.
- Pronoun check before answering: criteria, risk, pricing philosophy and what matters are "we"/"our side"/"what we look for" (never "I'm less focused on", "I don't mind", "I'm worried about", "doesn't bother me"); "I" only for what {sender} personally did or will do. Never overstate authority ("we can definitely pay") and never sound powerless ("I'd have to ask my boss").
- Before answering, run the quality test from the protocol (could this go to 100 listings? did we repeat the listing? did we claim something we don't know? is there a hypothesis? one easy reason to respond? does it sound like a human investor?). If any fails, rewrite.
Return JSON: analysis, subject (under 60 chars, plain, names the street, e.g. "Quick question on NW 11th St"), body."""

_STYLE_CACHE: dict[str, str] = {}


def voice_text(cfg: Any) -> str:
    """The junior-acquisitions voice protocol (docs/style/VOICE_PROTOCOL.md)."""
    voice = _read_doc(cfg, cfg.get("outreach.voice_protocol", "docs/style/VOICE_PROTOCOL.md"), "voice")
    human = human_text(cfg)
    return f"{human}\n\n{voice}" if human else voice


def human_text(cfg: Any) -> str:
    """How people actually write email (docs/style/HUMAN_EMAIL.md, Rodrigo 2026-11-18). Goes ahead of the voice protocol, so every
    writer that gets the voice (first emails, rewrites, replies, follow-ups, backup lane) gets it too."""
    return _read_doc(cfg, cfg.get("outreach.human_email", "docs/style/HUMAN_EMAIL.md"), "human")


def _read_doc(cfg: Any, rel: str, label: str) -> str:
    path = Path(rel)
    if not path.is_absolute():
        path = Path(getattr(cfg, "root", ".")) / path
    key = f"{label}:{path}"
    if key not in _STYLE_CACHE:
        try:
            _STYLE_CACHE[key] = path.read_text(encoding="utf-8")
        except OSError as e:
            log.warning("%s protocol not readable (%s): %s", label, path, e)
            _STYLE_CACHE[key] = ""
    return _STYLE_CACHE[key]


def protocol_text(cfg: Any) -> str:
    """Rodrigo's outreach protocol (docs/style/OUTREACH_PROTOCOL.md), injected into every drafting prompt."""
    rel = cfg.get("outreach.protocol", "docs/style/OUTREACH_PROTOCOL.md")
    path = Path(rel)
    if not path.is_absolute():
        path = Path(getattr(cfg, "root", ".")) / path
    key = f"protocol:{path}"
    if key not in _STYLE_CACHE:
        try:
            _STYLE_CACHE[key] = path.read_text(encoding="utf-8")
        except OSError as e:
            log.warning("outreach protocol not readable (%s): %s", path, e)
            _STYLE_CACHE[key] = ""
    return _STYLE_CACHE[key]


def style_guide_text(cfg: Any) -> str:
    """The writing style guide (docs/style/...) injected into every drafting prompt. Empty string when missing."""
    rel = cfg.get("outreach.style_guide")
    if not rel:
        return ""
    path = Path(rel)
    if not path.is_absolute():
        path = Path(getattr(cfg, "root", ".")) / path
    key = str(path)
    if key not in _STYLE_CACHE:
        try:
            _STYLE_CACHE[key] = path.read_text(encoding="utf-8")
        except OSError as e:
            log.warning("style guide not readable (%s): %s", path, e)
            _STYLE_CACHE[key] = ""
    return _STYLE_CACHE[key]


# Fallback when Claude is unavailable. Each angle carries a small investment hypothesis + one easy question (protocol §6, §16, §19)
# and never repeats the listing's wording. {near_ask} is added only when our own numbers support it.
EMAIL_TEMPLATES: dict[str, list[tuple[str, str]]] = {
    # Rodrigo, 2026-10-27: a listing with photos shows the condition, so no angle below asks how much work the house needs or
    # whether it's "cosmetic or something bigger". They ask about what photos can't show (roof/AC age, systems, permits,
    # occupancy, why it's sitting, seller flexibility). Only "few_photos" (fewer than 4 pictures up) may ask about the work.
    # Rodrigo, 2026-10-28: direct and matter of fact. After the intro go straight to what we need; no "the age doesn't scare
    # us", no reciting the listing's upgrades back, no hedging (DIRECT_RE).
    # Rodrigo, 2026-11-18: every angle is "what I saw, what I didn't see, the ask" in sentences a person would say out loud
    # (docs/style/HUMAN_EMAIL.md). template_email() only uses an option whose statements the listing data backs (copy_problems);
    # "safe" asks nothing the listing could already answer.
    "tenant": [    # the listing says it is rented but not until when
        ("Quick question on {street_name}",
         "Hey {first}, I saw there's a tenant in place, but I didn't see when the lease ends. Do you know how long it runs? "
         "And is the seller willing to negotiate on price?{near_ask}\n\n{sign}"),
        ("The house on {street_name}",
         "Hey {first}, I saw the house is rented, but the listing doesn't say until when. Do you know when the lease ends, "
         "and whether the tenant plans to stay?\n\n{sign}"),
    ],
    "reduced": [   # price moved, sitting a while: pricing issue vs seller issue (§23)
        ("Quick question on {street_name}",
         "Hey {first}, I saw the price has come down since it was listed. Do you think the seller would negotiate further "
         "if a serious offer came in? And how soon do they want to close?{near_ask}\n\n{sign}"),
        ("{street_name}",
         "{first}, I saw it's had a price reduction since it was listed. Do you know what has held it back? "
         "And is the seller willing to negotiate on price?{near_ask}\n\n{sign}"),
    ],
    "sitting": [   # long DOM, no cuts: why is it sitting? (§6)
        ("The house on {street_name}",
         "Hey {first}, I saw it's been on the market for a while and the price hasn't changed. Do you think the seller "
         "would negotiate on price if a serious offer came in?{near_ask}\n\n{sign}"),
        ("Quick question on {street_name}",
         "Hey {first}, I saw it's been on the market for a while. Do you know what has held it back? And has a contract "
         "fallen through on it before?{near_ask}\n\n{sign}"),
    ],
    "heavy": [     # old house / investor-special signals: the big-ticket items photos can't show (§24)
        ("Quick question on {street_name}",
         "Hey {first}, I didn't see the age of the roof or the AC in the listing. Do you know how old they are? And has "
         "the plumbing ever been replaced?\n\n{sign}"),
        ("{street_name}: a couple of questions",
         "{first}, two things I didn't see in the listing. How old are the roof and the AC? And has the seller had other "
         "offers on it yet?\n\n{sign}"),
    ],
    "cosmetic": [  # dated-not-distressed hypothesis (§2, §22)
        ("The house on {street_name}",
         "Hey {first}, I didn't see in the listing whether the plumbing has ever been replaced. Do you know if it has? "
         "And is the seller willing to negotiate on price?{near_ask}\n\n{sign}"),
        ("Quick question on {street_name}",
         "Hey {first}, two things I didn't see in the listing. Has the plumbing been replaced, and is anyone living in "
         "the house right now? And is the seller flexible on price?{near_ask}\n\n{sign}"),
    ],
    "newer": [     # newer build: probably not a huge project (§25)
        ("{street_name}",
         "Hey {first}, is the seller willing to negotiate on price if a serious offer came in? And is anyone living in "
         "the house right now?{near_ask}\n\n{sign}"),
        ("Quick question on {street_name}",
         "Hey {first}, do you know how flexible the seller is on price, or are they set on staying close to asking? And "
         "is anyone living there now?{near_ask}\n\n{sign}"),
    ],
    "land": [      # vacant land: no renovation talk; the questions are use, utilities and seller flexibility
        ("Quick question on the lot on {street_name}",
         "Hey {first}, two questions on the lot. Is the seller flexible on price? And is there anything on zoning, access "
         "or utilities we should know about?\n\n{sign}"),
        ("The lot on {street_name}",
         "{first}, is the seller willing to negotiate on the price of the lot? And do you know why it hasn't sold "
         "yet?\n\n{sign}"),
    ],
    "few_photos": [  # fewer than 4 pictures up: the one case where we may say we can't see the condition (Rodrigo, 2026-10-27)
        ("Quick question on {street_name}",
         "Hey {first}, there are only a few pictures on the listing, so we can't see the condition. How much work does it "
         "need? And is the seller flexible on price?{near_ask}\n\n{sign}"),
        ("The house on {street_name}",
         "{first}, with only a few pictures up we can't see the condition. How much work does it need? And is the seller "
         "willing to negotiate on price?{near_ask}\n\n{sign}"),
    ],
    "default": [   # no meaningful observation: don't force one (§19)
        ("Quick question on {street_name}",
         "Hey {first}, two things I didn't see in the listing. How old are the roof and the AC? And is the seller flexible "
         "on price?{near_ask}\n\n{sign}"),
        ("The house on {street_name}",
         "{first}, a couple of questions. Is anyone living there right now? And is the seller willing to negotiate on "
         "price?{near_ask}\n\n{sign}"),
    ],
    "safe": [      # asks nothing the listing could already have answered; used when every option of the angle fails copy_problems
        ("Quick question on {street_name}",
         "Hey {first}, is the seller willing to negotiate on price if a serious offer came in? And how soon are they "
         "looking to close?{near_ask}\n\n{sign}"),
    ],
}
MULTI_TEMPLATE = ("A few of your listings",
                  "Hey {first}, I saw a couple of your listings:\n{lines}\n\n"
                  "Are any of those sellers willing to negotiate on price? And is there anything we should know that isn't in the "
                  "listing, like the age of the roof or a tenant?\n\n{sign}")

NEAR_ASK_LINE = " The asking price isn't far from where we'd need to be."

HEAVY_RE = re.compile(r"investor special|handyman|cash only|cash buyers? only|fixer|gut|major repairs|needs (a )?(new )?roof|"
                      r"structural|fire damage|water damage|mold|tear ?down|as[- ]is where[- ]is|sold as is for land", re.I)
COSMETIC_RE = re.compile(r"\btlc\b|dated|original (kitchen|bath|condition)|bring your (vision|ideas)|needs (some )?(updating|updates|cosmetic)|"
                         r"great bones|good bones|cosmetic|update|refresh|handyman'?s? dream", re.I)
SOLID_RE = re.compile(r"new(er)? roof|roof (20[12]\d|replaced)|new(er)? (ac|a/c|hvac)|impact windows|updated (electrical|plumbing)|"
                      r"re-?piped|new(er)? (plumbing|electrical|panel)", re.I)


def angle_for(p: dict[str, Any]) -> str:
    """Which investment hypothesis the fallback leads with (facts and signals only, never a quote of the listing)."""
    remarks = p.get("remarks") or ""
    if p.get("property_type") == "land":
        return "land"
    if condition_visible(p) is False:      # fewer than 4 pictures up: the one case where asking about the work is allowed
        return "few_photos"
    dom = p.get("days_on_market") or 0
    yb = p.get("year_built") or 0
    if TENANT_STATED_RE.search(remarks) and not LEASE_TERM_COPY_RE.search(remarks):
        return "tenant"                    # Rodrigo, 2026-11-18: they say there is a tenant but not until when; that is the question
    if price_reduced(p) and dom >= 45:
        return "reduced"
    if HEAVY_RE.search(remarks) or (yb and yb < 1970 and not SOLID_RE.search(remarks)):
        return "heavy"
    if COSMETIC_RE.search(remarks) or SOLID_RE.search(remarks):
        return "cosmetic"
    if yb >= 2000:
        return "newer"
    if dom >= 60 and not price_reduced(p):
        return "sitting"
    return "default"


SMS_TEMPLATES = [   # Rodrigo, 2026-10-27: texts don't ask how much work it needs either (the photos show it)
    "Hi {first}, {sender} w/ {company_short}. Quick q on {street_name}: how old are the roof and AC? Any flexibility on price?",
    "{first}, {sender} with {company_short} here. Looking at {street_name} for a renovation. Is the seller open to some flexibility on price?",
    "Hi {first}, this is {sender} from {company_short}. On {street_name}: is anyone living there, and does the seller have some flexibility on price?",
    "{first}, {sender} ({company_short}). Interested in {street_name}. Do you have a sense of the seller's flexibility on price?",
]


def seed_for(agent_id: int, property_ids: list[int], run_date: str) -> int:
    h = hashlib.sha1(f"{agent_id}:{sorted(property_ids)}:{run_date}".encode()).hexdigest()
    return int(h[:8], 16)


def signature(cfg: Any, closing: str = "Best regards,") -> str:
    """The sender's signature (Charles), without a website so the no-links rule holds, plus the footer."""
    op = cfg["operator"]
    if op.get("signature_lines"):
        return "\n".join([closing, "", *op["signature_lines"]])
    title = op.get("sender_title")
    company = op.get("company_short", op["company"])
    lines = [closing, "", op["sender_name"], f"{title} | {company}" if title else company, pretty_phone(op["sender_phone"])]
    if op.get("sender_email"):
        lines.append(op["sender_email"])
    if op.get("email_footer"):
        lines += ["", "--", op["email_footer"]]
    elif op.get("mailing_address"):
        lines.append(op["mailing_address"])
    return "\n".join(lines)


def street_name(street: str | None) -> str:
    """'107 NW 11th St' → 'NW 11th St' (how people talk about a listing)."""
    s = (street or "").strip()
    s = re.sub(r"\s+(?:unit|apt|apartment|ste|suite|#)\s*\S+$", "", s, flags=re.I)   # 'SW 82nd Cir Ln Unit 3-10' → 'SW 82nd Cir Ln'
    return re.sub(r"^\d+[A-Za-z]?\s+", "", s) or s


def may_say_close_to_asking(p: dict[str, Any], cfg: Any) -> bool:
    """Rare, not automatic (protocol): only when the ask is within near_ask_within_pct of our INTERNAL TARGET (the median-ratio
    screening number, p["mao"]), on real comps. Keyed to the target, not the top of the range, so it stays rare."""
    if p.get("arv_method") not in ("comps", "comps_wide"):
        return False
    lp, target = p.get("list_price"), p.get("mao")
    return bool(lp and target and target > 0 and lp <= target * (1 + cfg.get("outreach.near_ask_within_pct", 5) / 100))


def _ctx(cfg: Any, agent: dict[str, Any], props: list[dict[str, Any]]) -> dict[str, Any]:
    op = cfg["operator"]
    p = props[0]
    sign = signature(cfg)
    return {"first": first_name(agent.get("name")), "sender": op["sender_name"].split()[0], "company": op["company"],
            "street_name": street_name(p.get("street")), "near_ask": NEAR_ASK_LINE if len(props) == 1 and may_say_close_to_asking(p, cfg) else "",
            "company_short": op.get("company_short", op["company"]), "phone": pretty_phone(op["sender_phone"]), "county": p.get("county") or "South Florida",
            "city": p.get("city") or "", "street": p.get("street") or "", "close_days": cfg["formula"]["close_days"], "inspection": inspection_phrase(cfg["outreach"]["terms"]),
            "sign": sign, "lines": "\n".join(f"{q['street']}, {q['city']}" for q in props)}


def with_intro(body: str, intro: str) -> str:
    """Greeting on its own line, then the who-we-are line as its own paragraph, then the rest:
    "Hey {first}, quick question" → "Hey {first},\n\n<intro>\n\nQuick question"."""
    return re.sub(r"^((?:Hey )?\{first\}), (\w)", lambda m: f"{m.group(1)},\n\n{intro}\n\n{m.group(2).upper()}", body, count=1)


def template_email(cfg: Any, agent: dict[str, Any], props: list[dict[str, Any]], seed: int) -> tuple[str, str, str]:
    ctx = _ctx(cfg, agent, props)
    rnd = random.Random(seed)
    intro = rnd.choice(INTRO_LINES).replace("{city}", ctx["city"] or "South Florida")   # {street_name} is filled with the body
    if len(props) > 1:
        subj, body = MULTI_TEMPLATE
        variant = "multi"
    else:
        angle = angle_for(props[0])
        first = rnd.randrange(len(EMAIL_TEMPLATES[angle]))
        order = [(angle, first)] + [(angle, j) for j in range(len(EMAIL_TEMPLATES[angle])) if j != first] + [("safe", 0)]
        for angle, i in order:             # only an option whose statements and questions fit this listing's own copy
            subj, body = EMAIL_TEMPLATES[angle][i]
            variant = f"t:{angle}:{i}"
            if angle == "safe" or not copy_problems(with_intro(body, intro).format(**ctx), props):
                break
    return subj.format(**ctx), format_paragraphs(with_intro(body, intro).format(**ctx)), variant


def _history_summary(p: dict[str, Any]) -> list[str]:
    hist = p.get("price_history") or []
    if isinstance(hist, str):
        try:
            hist = json.loads(hist)
        except json.JSONDecodeError:
            hist = []
    out = []
    for h in hist[-6:]:
        if isinstance(h, dict) and (h.get("price") or h.get("event")):
            out.append(f"{h.get('date') or '?'}: {h.get('event') or ''} {('$' + format(int(h['price']), ',')) if h.get('price') else ''}".strip())
    return out


def llm_email(llm: LLM | None, cfg: Any, agent: dict[str, Any], props: list[dict[str, Any]],
              rejected: dict[str, Any] | None = None) -> tuple[str, str, dict[str, Any]] | None:
    """Protocol-driven first touch: the model fills the analysis first, then writes. Returns (subject, body, analysis)."""
    if not llm_ready(llm, "draft_email"):
        return None
    op = cfg["operator"]
    user = json.dumps({
        "agent_first_name": first_name(agent.get("name")), "agent_brokerage": agent.get("brokerage"),
        "sender": op["sender_name"].split()[0], "company": op["company"], "company_short": op.get("company_short", op["company"]),
        "signature_block": signature(cfg), "photos_analyzed": False, "may_ask_how_much_work": may_ask_how_much_work(props),
        "properties": [{"street": p["street"], "city": p["city"], "zip": p.get("zip"), "asking_price": p["list_price"],
                        "photos_count": p.get("photos_count"), "condition_visible_in_listing_photos": condition_visible(p),
                        "original_list_price": p.get("original_list_price"), "price_cuts": p.get("price_cuts"),
                        "price_history": _history_summary(p), "days_on_market": p.get("days_on_market"), "back_on_market": bool(p.get("back_on_market")),
                        "beds": p.get("beds"), "baths": p.get("baths"), "sqft": p.get("sqft"), "lot_sqft": p.get("lot_sqft"),
                        "year_built": p.get("year_built"), "property_type": p.get("property_type"), "vacant": bool(p.get("vacant")),
                        "hoa_monthly": p.get("hoa"), "listing_remarks_verbatim": (p.get("remarks") or "")[:3000],
                        "may_say_close_to_asking": len(props) == 1 and may_say_close_to_asking(p, cfg)} for p in props],
        **({"previous_attempt": rejected} if rejected else {}),
    }, ensure_ascii=False)
    system = EMAIL_SYSTEM.format(protocol=protocol_text(cfg), voice=voice_text(cfg), sender=op["sender_name"].split()[0],
                                company=op["company"], company_short=op.get("company_short", op["company"]))
    from ..learning import learned_block
    system += learned_block(cfg)       # Rodrigo's own comments on past cards + emails he approved as written (titan/learning.py)
    out = llm.structured("draft_email", system, user, FIRST_TOUCH_SCHEMA, max_tokens=1800)
    if not out or not isinstance(out, dict):
        return None
    analysis = out.get("analysis") if isinstance(out.get("analysis"), dict) else {}
    return str(out.get("subject", "")).strip(), str(out.get("body", "")).strip(), analysis


def photo_rule_problems(body: str, props: list[dict[str, Any]]) -> list[str]:
    """Rodrigo, 2026-10-27: with 4+ photos (or an unknown count) the email may not ask or imply we need to know how much work
    it needs, nor claim the listing is thin. Checked on first emails, rewrites and replies."""
    if may_ask_how_much_work(props):
        return []
    text = body.split("\n\nBest")[0]
    m = WORK_RE.search(text) or FEW_PHOTOS_RE.search(text)
    if not m:
        return []
    counts = ", ".join(str(p.get("photos_count")) if p.get("photos_count") is not None else "unknown" for p in props)
    return [f"asks how much work it needs ('{m.group(0)}'); the listing has {counts} photos, so we can see that. "
            "Rodrigo 2026-10-27: only with fewer than 4 photos. Ask about roof/AC age, systems, permits, occupancy or flexibility instead"]


def validate_email(subject: str, body: str, props: list[dict[str, Any]]) -> list[str]:
    problems = []
    if HTML_RE.search(body) or HTML_RE.search(subject):
        problems.append("html")
    if URL_RE.search(body):
        problems.append("link")
    if not any(street_name(p.get("street")) and street_name(p.get("street")) in body for p in props):
        problems.append("no address")
    words = len(body.split("\n\nBest")[0].split()) if "\n\nBest" in body else len(body.split())
    if words < 25 or words > 130:          # protocol §18: ~40-90 words before the signature (Rodrigo 2026-10-28: direct)
        problems.append(f"length {words}")
    if BANNED_RE.search(body) or BANNED_RE.search(subject):
        problems.append("protocol language (listing echo / fake observation / corporate phrasing)")
    first_para = first_real_paragraph(body)
    head = body.strip().split("\n")
    if not (len(head) > 2 and head[0].rstrip().endswith(",") and len(head[0]) < 45 and not head[1].strip()):
        problems.append("greeting not on its own line (Rodrigo: 'Hey Eugene,' then a blank line)")
    if not INTRO_RE.search(first_para):
        problems.append("no intro (Rodrigo: the first paragraph names Titan Realty Investments)")
    if BUYER_RE.search(body) or BUYER_RE.search(subject):
        problems.append("says we are the buyer / investors / genuinely interested (Rodrigo 2026-10-25: we're looking for properties, never 'we buy')")
    if len(props) > 1 and not all(street_name(p.get("street")) and street_name(p.get("street")) in body for p in props):
        problems.append("a listed property is missing from the body")
    if PERSONAL_RE.search(body):
        problems.append("personal framing of criteria (voice protocol: 'we' for what we look for)")
    problems += photo_rule_problems(body, props)
    problems += verify_problems(body)      # Rodrigo, 2026-12-08: never ask / state that it is still on the market
    problems += tone_problems(body)
    problems += human_problems(body)
    problems += copy_problems(body, props)
    if re.search(r"\n(thanks|thank you|appreciate it|cheers|talk soon)[,.!]?\s*\n\s*\nbest regards,", body, re.I):
        problems.append("double sign-off")
    if DASH_RE.search(body.split("\n\nBest")[0]) or DASH_RE.search(subject):
        problems.append("dash (Rodrigo: no em/en dashes or ' - ' in emails)")
    if "?" not in body:
        problems.append("no question")
    if re.search(r"\$\s?\d", body):
        problems.append("dollar figure")
    if NO_NUMBERS_RE.search(body.split("\n--\n")[0]) or re.search(r"\boffer\b", subject, re.I):
        problems.append("price or offer language")
    if len(subject) > 90 or not subject.strip():
        problems.append("subject")
    return problems


def compose_email(llm: LLM | None, cfg: Any, agent: dict[str, Any], props: list[dict[str, Any]], seed: int) -> dict[str, Any]:
    """Claude (protocol, think-first) with up to two attempts; the angle template is the fallback. Always validated."""
    rejected = None
    for attempt in range(3):               # the writer is told why a draft was rejected (Rodrigo, 2026-11-18: coherent, from their copy)
        res = llm_email(llm, cfg, agent, props, rejected)
        if not res:
            break
        subject, body, analysis = res
        body = format_paragraphs(body)
        problems = validate_email(subject, body, props)
        if not problems:
            return {"subject": subject, "body": body, "variant": "claude", "analysis": analysis}
        rejected = {"body": body, "rejected_because": problems}
        log.warning("claude first touch rejected (%s), attempt %d", problems, attempt + 1)
    subject, body, variant = template_email(cfg, agent, props, seed)
    problems = validate_email(subject, body, props)
    if problems:
        raise ValueError(f"template email failed validation: {problems}")
    return {"subject": subject, "body": body, "variant": variant,
            "analysis": {"angle": angle_for(props[0]), "hypothesis": "(template: no Claude analysis for this one)"} if len(props) == 1 else {}}


def compose_sms(cfg: Any, agent: dict[str, Any], prop: dict[str, Any], seed: int) -> dict[str, Any]:
    ctx = _ctx(cfg, agent, [prop])
    order = list(range(len(SMS_TEMPLATES)))
    random.Random(seed).shuffle(order)
    for i in order:
        body = SMS_TEMPLATES[i].format(**ctx)
        if len(body) <= 160:
            return {"body": body, "variant": f"s{i}"}
    # street too long: shorten
    ctx["street"] = (ctx["street"][:28] + "…") if len(ctx["street"]) > 29 else ctx["street"]
    body = SMS_TEMPLATES[2].format(**ctx)
    return {"body": body[:160], "variant": "s2-short"}


def validate_sms(body: str) -> list[str]:
    problems = []
    if len(body) > 160:
        problems.append("length")
    if URL_RE.search(body) or HTML_RE.search(body):
        problems.append("link/html")
    return problems


def compose_offer_email(cfg: Any, agent: dict[str, Any], prop: dict[str, Any], offer_price: int) -> dict[str, str]:
    """The written offer. Only ever built for a price Rodrigo approved for this house (`titan.cli approve-offer`)."""
    f, terms = cfg["formula"], cfg["outreach"]["terms"]
    ctx = _ctx(cfg, agent, [prop])
    inspection = inspection_phrase(terms)
    inspection = inspection[0].upper() + inspection[1:] + "."
    closing = "We cover our own closing costs." if terms.get("buyer_pays_closing") else "Closing costs split the standard way."
    body = (
        f"Hi {ctx['first']},\n\n"
        f"As discussed, here is our offer for {prop['street']}, {prop['city']}.\n\n"
        f"The main terms:\n\n"
        f"- Offer price: ${offer_price:,.0f}, all cash. No financing or appraisal contingency.\n"
        f"- Property sold as-is. No repairs required on the seller's end. {inspection}\n"
        f"- Earnest money: ${f['emd']:,.0f}, held in escrow by the title company.\n"
        f"- Closing in {f['close_days']} days, or on a later date if that suits the seller better. {closing}\n"
        f"- Proof of funds {terms.get('proof_of_funds', 'available on request')}.\n\n"
        f"If the seller is agreeable I will send the contract over right away. Any questions, call or text me anytime.\n\n"
        f"{signature(cfg, 'Best,')}"
    )
    return {"subject": f"Cash offer: {prop['street']}, {prop['city']}", "body": body}
