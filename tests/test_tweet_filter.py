"""Tests for core.tweet_filter.

Two-stage filter: regex heuristics first (no client needed), then a
Claude semantic judge that we mock. Mirrors the mocking pattern in
`tests/test_youtube_title_generator.py` — SimpleNamespace + MagicMock to
match the anthropic SDK response shape.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.tweet_filter import (
    CURRENT_EVENT_RULE,
    contains_profanity,
    is_current_event_tweet,
    is_postable_tweet,
    is_retweet,
)


def _mock_client_returning(text: str) -> MagicMock:
    """Build a MagicMock anthropic client whose messages.create returns `text`
    as a single text block — matches the SDK response shape used in
    core/tweet_filter._llm_judge."""
    response = SimpleNamespace(content=[SimpleNamespace(type="text", text=text)])
    client = MagicMock()
    client.messages.create.return_value = response
    return client


class TestRegexStage:
    """Stage 1 — no client is needed because regex rejects before LLM call.

    Passing a MagicMock client and asserting it was never called confirms
    we short-circuited at the regex stage rather than accidentally falling
    through to the LLM.
    """

    def test_empty_string_rejected(self):
        client = MagicMock()
        keep, reason = is_postable_tweet("", client=client)
        assert keep is False
        assert reason == "empty"
        client.messages.create.assert_not_called()

    def test_whitespace_only_rejected(self):
        client = MagicMock()
        keep, reason = is_postable_tweet("   \n  ", client=client)
        assert keep is False
        assert reason == "empty"
        client.messages.create.assert_not_called()

    def test_retweet_prefix_rejected(self):
        client = MagicMock()
        keep, reason = is_postable_tweet(
            "RT @AlexHormozi: Be happy to pay the price or be resentful. "
            "But it's not going to change the cost of getting what you want.",
            client=client,
        )
        assert keep is False
        assert reason == "retweet"
        client.messages.create.assert_not_called()

    def test_retweet_prefix_case_insensitive(self):
        client = MagicMock()
        keep, reason = is_postable_tweet("rt @someone: this is a real tweet body that's long enough", client=client)
        assert keep is False
        assert reason == "retweet"

    def test_https_url_rejected(self):
        client = MagicMock()
        keep, reason = is_postable_tweet(
            "Read this great article https://example.com/article it's amazing",
            client=client,
        )
        assert keep is False
        assert reason == "hyperlink"
        client.messages.create.assert_not_called()

    def test_tco_shortlink_rejected(self):
        client = MagicMock()
        keep, reason = is_postable_tweet(
            "Just wrote about scaling teams t.co/abc123 check it out",
            client=client,
        )
        assert keep is False
        assert reason == "hyperlink"

    def test_www_link_rejected(self):
        client = MagicMock()
        keep, reason = is_postable_tweet(
            "More on this at www.acquisition.com really worth reading",
            client=client,
        )
        assert keep is False
        assert reason == "hyperlink"

    def test_ascii_ellipsis_truncation_rejected(self):
        client = MagicMock()
        keep, reason = is_postable_tweet("My assistant lost $20,000...", client=client)
        assert keep is False
        assert reason == "truncated"
        client.messages.create.assert_not_called()

    def test_unicode_ellipsis_truncation_rejected(self):
        client = MagicMock()
        keep, reason = is_postable_tweet("My assistant lost $20,000…", client=client)
        assert keep is False
        assert reason == "truncated"

    def test_too_short_rejected(self):
        client = MagicMock()
        keep, reason = is_postable_tweet("Short tweet.", client=client)
        assert keep is False
        assert reason == "too_short"
        client.messages.create.assert_not_called()

    def test_profanity_rejected_before_llm(self):
        """Operator rule: a tweet containing "fuck" never reaches LinkedIn,
        so it must short-circuit at the regex stage — no LLM spend, and no
        chance the semantic judge keeps it as a "complete" thought."""
        client = MagicMock()
        keep, reason = is_postable_tweet(
            "Stop waiting for permission. Nobody is coming to save you, so fuck it and ship.",
            client=client,
        )
        assert keep is False
        assert reason == "profanity"
        client.messages.create.assert_not_called()

    def test_profanity_is_case_insensitive_and_matches_variants(self):
        """Substring match on purpose: FUCK / fucking / motherfucker all count.
        Apify returns the raw tweet body, so casing is whatever the author typed."""
        client = MagicMock()
        for text in (
            "I DON'T GIVE A FUCK what they think, just do the work every single day.",
            "Most people are too busy fucking around to notice the opportunity in front of them.",
            "Be the motherfucker who shows up when it's boring, not just when it's exciting.",
        ):
            keep, reason = is_postable_tweet(text, client=client)
            assert keep is False, text
            assert reason == "profanity", text
        client.messages.create.assert_not_called()

    def test_retweet_beats_other_tags(self):
        """`RT @x: hi` matches both retweet and too_short — retweet should win
        because it's the more specific/useful tag for logging."""
        client = MagicMock()
        keep, reason = is_postable_tweet("RT @x: hi", client=client)
        assert reason == "retweet"


class TestContainsProfanity:
    """`contains_profanity` is the shared helper both LinkedIn paths call —
    Leila through `is_postable_tweet`, Alex directly from the tweet-card
    LinkedIn leg. Test it on its own so a future change to the regex is
    caught even if one caller's test is loosened."""

    def test_detects_word(self):
        assert contains_profanity("fuck") is True
        assert contains_profanity("what the Fuck") is True
        assert contains_profanity("#fuckit") is True

    def test_clean_text_passes(self):
        assert contains_profanity("Hire slow, fire fast.") is False
        assert contains_profanity("") is False

    def test_not_a_general_profanity_list(self):
        """Only the one word the operator asked for — other swears still pass
        (they're handled, if at all, by the Claude judge's taste, not here)."""
        assert contains_profanity("This is damn good advice.") is False


class TestIsRetweet:
    """`is_retweet` — the narrow retweet-only check the Threads crosspost
    pipeline uses. Unlike `is_postable_tweet`, it flags ONLY the `RT @`
    prefix and leaves links/short/truncated tweets alone."""

    def test_retweet_prefix(self):
        assert is_retweet("RT @AlexHormozi: great point about pricing") is True

    def test_case_insensitive(self):
        assert is_retweet("rt @x: lower-case retweet prefix") is True

    def test_leading_whitespace(self):
        assert is_retweet("  RT @y: leading whitespace before prefix") is True

    def test_normal_tweet_kept(self):
        assert is_retweet("Hire slow, fire fast.") is False

    def test_rt_not_at_start_kept(self):
        """"RT" mid-sentence or without an @ handle is not a retweet."""
        assert is_retweet("My RT strategy is simple") is False

    def test_rt_without_at_kept(self):
        assert is_retweet("RT this if you agree") is False

    def test_links_and_short_tweets_kept(self):
        """Narrower than is_postable_tweet — these would be rejected there
        but is_retweet leaves them alone (Threads supports them)."""
        assert is_retweet("Read more at https://example.com") is False
        assert is_retweet("Short.") is False


class TestLLMStage:
    """Stage 2 — runs only after regex passes. We feed clean-looking text
    and mock the Anthropic response to control the verdict."""

    _CLEAN_TWEET = (
        "Hire slow, fire fast. Every founder learns this the hard way "
        "after their first bad hire."
    )

    def test_llm_keeps_complete_tweet(self):
        client = _mock_client_returning('{"keep": true, "reason": "complete"}')
        keep, reason = is_postable_tweet(self._CLEAN_TWEET, client=client)
        assert keep is True
        assert reason == "complete"
        client.messages.create.assert_called_once()

    def test_llm_rejects_fragment(self):
        client = _mock_client_returning('{"keep": false, "reason": "fragment"}')
        keep, reason = is_postable_tweet(
            "and that's why every founder eventually has to learn this lesson",
            client=client,
        )
        assert keep is False
        assert reason == "fragment"

    def test_llm_rejects_reply(self):
        client = _mock_client_returning('{"keep": false, "reason": "reply"}')
        keep, reason = is_postable_tweet(
            "yes this is exactly what I have been saying for years now",
            client=client,
        )
        assert keep is False
        assert reason == "reply"

    def test_api_call_shape(self):
        """The LLM call uses the same shape as youtube_title_generator —
        Sonnet 4.6, thinking disabled, structured JSON schema."""
        client = _mock_client_returning('{"keep": true, "reason": "complete"}')
        is_postable_tweet(self._CLEAN_TWEET, client=client)
        kwargs = client.messages.create.call_args.kwargs
        assert kwargs["model"] == "claude-sonnet-4-6"
        assert kwargs["thinking"] == {"type": "disabled"}
        assert kwargs["messages"] == [{"role": "user", "content": self._CLEAN_TWEET}]
        assert kwargs["output_config"]["format"]["type"] == "json_schema"
        schema = kwargs["output_config"]["format"]["schema"]
        assert set(schema["required"]) == {"keep", "reason"}
        assert schema["additionalProperties"] is False

    def test_sdk_error_propagates(self):
        """A flaky API key shouldn't silently fall through to "keep" — the
        cron caller catches and skips, but the filter itself raises."""
        client = MagicMock()
        client.messages.create.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            is_postable_tweet(self._CLEAN_TWEET, client=client)

    def test_malformed_json_raises(self):
        client = _mock_client_returning("not json at all")
        with pytest.raises(Exception):  # json.JSONDecodeError
            is_postable_tweet(self._CLEAN_TWEET, client=client)

    def test_missing_keep_field_raises(self):
        client = _mock_client_returning('{"reason": "complete"}')
        with pytest.raises(KeyError):
            is_postable_tweet(self._CLEAN_TWEET, client=client)


class TestCurrentEventTweet:
    """is_current_event_tweet — the operator's "no tweets about recent
    events" rule. Regex stage first (no client), then the mocked LLM."""

    _EVERGREEN = "Your goals get easier to accomplish when you become harder to distract."

    def test_rip_tribute_caught_by_regex_without_llm(self):
        """The tweet that triggered the rule. Must be caught with no API
        call, so it's blocked even on crons that have no Anthropic key."""
        client = MagicMock()
        assert is_current_event_tweet(
            "RIP Warren Buffett. End of an era. You will be missed.", client=client
        ) is True
        client.messages.create.assert_not_called()

    def test_rest_in_peace_caught_by_regex(self):
        client = MagicMock()
        assert is_current_event_tweet("Rest in peace to a legend.", client=client) is True
        client.messages.create.assert_not_called()

    def test_lowercase_rip_verb_is_not_a_tribute(self):
        """"rip the band-aid off" must reach the LLM, not be regex-rejected."""
        client = _mock_client_returning('{"keep": true, "reason": "evergreen"}')
        assert is_current_event_tweet(
            "Just rip the band-aid off and have the hard conversation.", client=client
        ) is False
        client.messages.create.assert_called_once()

    def test_llm_flags_news_reaction(self):
        client = _mock_client_returning('{"keep": false, "reason": "current_event"}')
        assert is_current_event_tweet(
            "Crazy to watch the market drop 8% this morning. Stay calm.", client=client
        ) is True

    def test_llm_keeps_evergreen(self):
        client = _mock_client_returning('{"keep": true, "reason": "evergreen"}')
        assert is_current_event_tweet(self._EVERGREEN, client=client) is False

    def test_uses_current_event_prompt_not_the_leila_judge(self):
        client = _mock_client_returning('{"keep": true, "reason": "evergreen"}')
        is_current_event_tweet(self._EVERGREEN, client=client)
        system = client.messages.create.call_args.kwargs["system"]
        assert "evergreen" in system
        assert CURRENT_EVENT_RULE in system

    def test_missing_api_key_falls_back_to_regex_only(self, monkeypatch):
        """No key -> don't raise (that would make callers skip EVERY tweet
        and silently stop pipelines that never needed a key before)."""
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        assert is_current_event_tweet(self._EVERGREEN) is False

    def test_sdk_error_propagates(self):
        client = MagicMock()
        client.messages.create.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            is_current_event_tweet(self._EVERGREEN, client=client)

    def test_rule_is_in_both_existing_judges(self):
        """One definition, spliced into every prompt that judges tweets."""
        from core import bank_post_reviewer, tweet_filter

        assert CURRENT_EVENT_RULE in tweet_filter._SYSTEM_PROMPT
        assert CURRENT_EVENT_RULE in bank_post_reviewer._SYSTEM_PROMPT
