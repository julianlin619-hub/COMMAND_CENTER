"""Decide whether an Apify-sourced tweet is "postable" as a standalone quote card.

The LinkedIn-Leila cron renders each fresh @LeilaHormozi tweet onto a
1080×1080 square image and queues it on Buffer. That image stands alone —
no thread context, no link preview, no parent tweet. Anything Apify returns
that isn't a complete, self-contained piece of Leila's writing reads as
junk on LinkedIn.

Examples of junk that triggered this module:
  - `RT @AlexHormozi: …` — retweets carry someone else's voice and the
    "RT @handle:" prefix looks terrible on a quote card.
  - `Check this out https://t.co/xyz` — the link target is gone once you
    strip the tweet onto a square; the post becomes a dangling reference.
  - `My assistant lost $20,000…` — clearly the caption of a screenshot
    quote-tweet, truncated and meaningless without the image it cited.

Two-stage filter:

  Stage 1 — cheap regex pass. Catches the obvious patterns above with no
  network call. Reuses the same hyperlink regex as
  `cron/threads_leila_cron.py` so the two pipelines stay consistent on
  what counts as a "link-bearing" tweet.

  Stage 2 — Claude semantic judge. Reached only for tweets that pass the
  regex pass. Decides whether the text reads as a complete standalone
  thought from Leila Hormozi, or whether it's a fragment / reply /
  screenshot caption that regex couldn't catch.

Errors from the Anthropic SDK propagate — the caller treats failure as
"skip this tweet" so a flaky API key or rate limit doesn't fan out into
a flood of unfiltered posts. Same philosophy as
`core/youtube_title_generator.py:errors propagate to the caller`.
"""

from __future__ import annotations

import json
import logging
import os
import re

import anthropic

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Stage 1 — regex heuristics
# ─────────────────────────────────────────────────────────────────────────────

# Same hyperlink pattern as cron/threads_leila_cron.py:75-78. Catches:
#   - http:// or https:// followed by any non-whitespace
#   - www. followed by a domain-ish token
#   - bare t.co/... shortlinks (defensive; Apify usually includes the
#     https:// prefix but has occasionally stripped it)
_HYPERLINK_RE = re.compile(
    r"(https?://\S+|www\.\S+|\bt\.co/\S+)",
    re.IGNORECASE,
)

# Retweet prefix as Apify returns it (raw tweet body). Case-insensitive
# because some scraper versions normalize "Rt @" / "rt @" differently.
_RETWEET_RE = re.compile(r"^\s*RT\s+@", re.IGNORECASE)

# Quote-card text needs enough body to look intentional on a 1080×1080
# canvas. Anything shorter than this is almost always a reply fragment
# ("yes", "exactly this", "lol same"). Tuned by eye against past Leila
# posts — her shortest standalone-quotable tweets sit around 30-40 chars,
# so 25 is a conservative floor.
_MIN_TWEET_CHARS = 25

# Operator rule (Oct 2026): LinkedIn is the one surface where profanity is
# off-brand for both Alex and Leila, so any tweet containing "fuck" is
# dropped from the LinkedIn legs entirely — not censored, not asterisked,
# just never used. Substring match (not \b word boundary) on purpose so
# "fucking", "fucked", "motherfucker", "#fuckit" all trip it; the cost of a
# false positive here is one skipped tweet, the cost of a miss is a swear
# word on a LinkedIn quote card. Case-insensitive because Apify returns the
# raw tweet body and Alex sometimes writes in all caps.
_PROFANITY_RE = re.compile(r"fuck", re.IGNORECASE)


def contains_profanity(text: str) -> bool:
    """True if `text` contains a word we never want on a LinkedIn card.

    Shared by both LinkedIn paths so the rule lives in exactly one place:
      - cron/linkedin_leila_cron.py via `is_postable_tweet()` (regex stage,
        reason tag "profanity"), and
      - cron/_tweet_card_legs.py's LinkedIn leg of the Alex tweet-card
        fan-out, which checks it directly and skips the leg with status
        "skipped_profanity" while FB/IG/Pinterest still ship.

    Deliberately NOT a general profanity list — the operator asked for one
    specific word. Add to `_PROFANITY_RE` if that list grows.
    """
    return bool(_PROFANITY_RE.search(text))


def is_retweet(text: str) -> bool:
    """True if `text` is a retweet (starts with the `RT @` prefix as Apify
    returns it).

    Case-insensitive — some scraper versions normalize the prefix differently
    ("Rt @" / "rt @"). Reuses the same `_RETWEET_RE` pattern as the LinkedIn
    quote-card filter so the two pipelines agree on what counts as a retweet.

    Used by the Threads crosspost pipeline (`cron/threads_cron.py`) to skip
    reposting someone else's retweeted content. Note this is intentionally
    narrower than `is_postable_tweet()`: it flags ONLY retweets, leaving
    links/short/truncated tweets alone — Threads supports those, unlike the
    1080×1080 LinkedIn quote cards this module's LLM judge was built for.
    """
    return bool(_RETWEET_RE.match(text.strip()))


def _regex_reject(text: str) -> str | None:
    """Return a short reason tag if regex rejects the tweet, else None.

    Order matters — more specific patterns come first so the reason tag
    in the log line is the most useful one ("retweet" beats "too_short"
    for `RT @x: hi`).
    """
    stripped = text.strip()
    if not stripped:
        return "empty"
    if _RETWEET_RE.match(stripped):
        return "retweet"
    if _HYPERLINK_RE.search(stripped):
        return "hyperlink"
    if contains_profanity(stripped):
        return "profanity"
    # Both ASCII triple-dot and Unicode ellipsis (U+2026). Apify has
    # returned both depending on whether Twitter's own truncation or the
    # author's typed text is at the end.
    if stripped.endswith("...") or stripped.endswith("…"):
        return "truncated"
    if len(stripped) < _MIN_TWEET_CHARS:
        return "too_short"
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Current-events rule (shared by every tweet pipeline)
# ─────────────────────────────────────────────────────────────────────────────

# Operator rule (Dec 2026): tweets that react to something happening in the
# news right now must never enter the automation. The example that triggered
# it: "RIP Warren Buffett. End of an era. You will be missed." Fine on X the
# day it was written — but our pipelines re-publish tweets days, months or
# years later (the bank is drawn from at random forever), and a condolence
# post resurfacing next spring is embarrassing at best.
#
# The definition lives here ONCE and is spliced into every LLM prompt that
# judges tweets (the Leila LinkedIn judge below, the Threads bank reviewer in
# core/bank_post_reviewer.py, and the dedicated classifier at the bottom of
# this file) so the pipelines can't drift apart on what "current event" means.
CURRENT_EVENT_RULE = """**Reacts to a current / recent real-world event** — the post only makes sense in the days around a specific news moment: someone's death or a tribute ("RIP …", "End of an era", "you will be missed"), breaking news, an election or political development, a disaster or tragedy, a market crash or rally happening "right now", a sports result, a company's news of the week, or a viral controversy. Ask: "would this still read naturally if it were posted a year from now?" If no, reject.
   This is NOT about naming famous people or old events. Evergreen lessons that quote or reference them stay: "One of my favorite Warren Buffett quotes: …" or "In 2008 everyone who kept buying got rich" are fine."""

# Cheap pre-check that needs no API key: an all-caps "RIP" / "R.I.P." or a
# spelled-out "rest in peace" is a tribute post essentially every time.
# "RIP" is matched case-SENSITIVELY on purpose so the verb in "rip the
# band-aid off" doesn't trip it.
_TRIBUTE_RE = re.compile(r"\bRIP\b|\bR\.I\.P\b|\b[Rr]est in peace\b")


# ─────────────────────────────────────────────────────────────────────────────
# Stage 2 — Claude semantic judge
# ─────────────────────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = """You decide whether a tweet from Leila Hormozi (@LeilaHormozi, founder of Acquisition.com) is ready to be rendered as a standalone 1080×1080 quote-card image on LinkedIn.

The card shows only the tweet text — no thread context, no parent tweet, no link preview, no images. The viewer sees one self-contained block of writing on a black background.

## Your job

Return JSON: `{"keep": boolean, "reason": "short_tag"}`.

KEEP if the tweet reads as a complete, self-contained statement, observation, piece of advice, or rhetorical question that Leila could have written as a standalone LinkedIn post.

REJECT if the tweet is any of:

1. **A fragment of a longer tweet or thread** — starts mid-sentence, ends on a cliffhanger, or references "it" / "that" / "this" / "they" with no antecedent inside the tweet itself.
2. **A reply that only makes sense given the parent tweet** — answering a question we can't see, or agreeing with a statement we can't see ("yes exactly", "this is so true", "agreed 100%").
3. **A caption for an image or screenshot that isn't carrying over** — phrases like "look at this", "see below", "👇", or text that's clearly pointing at something the LinkedIn viewer won't see.
4. **A retweet body without the RT @ prefix** — content that's quoting someone else's words rather than being Leila's own writing.
5. **A back-and-forth quote-tweet snippet** — text that only makes sense paired with the tweet it's quoting.
6. """ + CURRENT_EVENT_RULE + """

## Examples

KEEP — `{"keep": true, "reason": "complete"}`:
- "Hire slow, fire fast. Every founder learns this the hard way."
- "The hardest part of scaling isn't the work. It's saying no to good opportunities so you can say yes to great ones."
- "If your team can't run the business without you for two weeks, you don't own a business — you own a job."

REJECT — `{"keep": false, "reason": "<tag>"}`:
- "and that's why you have to do it anyway" → `fragment`
- "yes this is exactly what I mean" → `reply`
- "look at this 👇" → `caption`
- "@founderhabits said it best — 'the best founders treat every hire like it's their first'" → `quoting_others`
- "RIP Warren Buffett. End of an era. You will be missed." → `current_event`

## Output format

Return a single JSON object with `keep` (boolean) and `reason` (short snake_case tag). No prose, no explanation, no other fields."""

_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "keep": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["keep", "reason"],
    "additionalProperties": False,
}


def _llm_judge(
    text: str,
    *,
    client: anthropic.Anthropic,
    system: str = _SYSTEM_PROMPT,
) -> tuple[bool, str]:
    """Ask Claude whether `text` reads as a clean standalone tweet.

    `system` defaults to the Leila quote-card judge; the current-events
    classifier below passes its own prompt and reuses everything else
    (model, JSON schema, parsing) so there is one LLM call shape to maintain.

    Returns (keep, reason_tag). Raises on SDK error, malformed JSON, or
    missing schema fields — the caller decides whether to skip or retry.
    Matches the propagation policy in core/youtube_title_generator.py.
    """
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=128,
        thinking={"type": "disabled"},
        system=system,
        messages=[{"role": "user", "content": text}],
        output_config={"format": {"type": "json_schema", "schema": _OUTPUT_SCHEMA}},
    )

    raw = next(b.text for b in response.content if b.type == "text")
    parsed = json.loads(raw)
    keep = bool(parsed["keep"])
    reason = str(parsed.get("reason", "")).strip() or ("complete" if keep else "rejected")
    return keep, reason


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────


def is_postable_tweet(
    text: str,
    *,
    client: anthropic.Anthropic | None = None,
) -> tuple[bool, str]:
    """Return (is_postable, reason_tag) for a single tweet body.

    Stage 1 — regex heuristics. If any fire, return immediately with the
    matched reason tag (`empty`, `retweet`, `hyperlink`, `profanity`,
    `truncated`, `too_short`). No LLM call is made in this path, so junk tweets are
    cheap to filter.

    Stage 2 — Claude semantic judge. Only reached when regex passes. The
    LLM tags survivors with `complete` (keep) or one of `fragment`,
    `reply`, `caption`, `quoting_others`, `current_event`, `rejected` (drop).

    Pass `client` to inject a mock in tests. In production we lazily
    construct an `anthropic.Anthropic()` which reads `ANTHROPIC_API_KEY`
    from env. SDK errors propagate — the cron caller logs and skips the
    tweet rather than treating failure as implicit pass.
    """
    regex_reason = _regex_reject(text)
    if regex_reason is not None:
        return False, regex_reason

    if client is None:
        client = anthropic.Anthropic()

    return _llm_judge(text, client=client)


# ─────────────────────────────────────────────────────────────────────────────
# Current-events classifier (for pipelines with no other LLM stage)
# ─────────────────────────────────────────────────────────────────────────────

_CURRENT_EVENT_PROMPT = """You screen tweets from business creators (Alex and Leila Hormozi) before an automation re-publishes them on other social platforms — sometimes the same day, often months or years later.

Your only job: decide whether the tweet is evergreen, or whether it is tied to a news moment and will read as stale or tone-deaf later.

Return JSON: `{"keep": boolean, "reason": "short_tag"}`.

REJECT — `{"keep": false, "reason": "current_event"}` — if the tweet:

- """ + CURRENT_EVENT_RULE + """

KEEP — `{"keep": true, "reason": "evergreen"}` — everything else. Do NOT judge quality, completeness, tone or profanity; other filters handle those. When a tweet is general business / life advice with no news hook, keep it.

## Examples

REJECT:
- "RIP Warren Buffett. End of an era. You will be missed."
- "Crazy to watch the market drop 8% this morning. Stay calm."
- "Congrats to the Chiefs. What a game."
- "Whatever you think of last night's election result, get back to work."

KEEP:
- "One of my favorite practical Warren Buffett quotes: you can't make a baby in one month by getting nine women pregnant."
- "Charlie Munger and Warren Buffett's health enabled the compounding of their wealth."
- "Recessions are when fortunes are made. Keep advertising when everyone else stops."
- "The reason it's hard isn't because it's actually hard, but because you thought it would be easy."

Return a single JSON object with `keep` (boolean) and `reason` (short snake_case tag). No prose, no explanation, no other fields."""


def is_current_event_tweet(
    text: str,
    *,
    client: anthropic.Anthropic | None = None,
) -> bool:
    """True if `text` reacts to a current/recent event and must not be reused.

    Called by every pipeline that takes tweets in WITHOUT already running
    one of the LLM judges above: the daily bank sync (so newsy tweets never
    enter tweet_bank and can't resurface later), the Threads crossposts,
    the tweet-card fan-out, and the Instagram solo post.

    Stage 1 — `_TRIBUTE_RE`, no network call.
    Stage 2 — Claude, with `_CURRENT_EVENT_PROMPT`.

    Missing ANTHROPIC_API_KEY: several of those crons ran without an
    Anthropic key before this rule existed, so rather than have a missing
    key silently stop a whole pipeline from posting, we log a warning and
    fall back to the regex alone. Once the key IS set, SDK errors propagate
    like the other judges — callers catch and skip the tweet, so a flaky
    API can't let a newsy tweet through.
    """
    if _TRIBUTE_RE.search(text):
        return True

    if client is None:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            logger.warning(
                "ANTHROPIC_API_KEY not set — current-events check is regex-only "
                "for this run (set the key on this cron service to enable it)"
            )
            return False
        client = anthropic.Anthropic()

    keep, _reason = _llm_judge(text, client=client, system=_CURRENT_EVENT_PROMPT)
    return not keep
