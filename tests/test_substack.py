"""Tests for the Substack adapter and cron's tweet picker (no network, no DB)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from core.buffer import send_to_buffer
from core.models import Post
from cron.substack_cron import pick_tweets
from platforms.substack import SUBSTACK_CHANNEL_ID, Substack


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setenv("BUFFER_ACCESS_TOKEN", "test-token")


def test_create_post_sends_full_text_with_no_media():
    text = "Long note. " * 60  # well past the 150-char default truncation
    with patch(
        "core.buffer._buffer_request",
        return_value={"createPost": {"post": {"id": "buf1"}}},
    ) as request:
        assert Substack().create_post(Post(platform="substack", caption=text)) == "buf1"

    sent = request.call_args.args[1]["input"]
    assert sent["text"] == text
    assert sent["assets"] == []
    assert sent["channelId"] == SUBSTACK_CHANNEL_ID
    assert sent["mode"] == "addToQueue"


def test_empty_media_list_is_still_rejected():
    with pytest.raises(ValueError):
        send_to_buffer("channel", "caption", [])


def test_pick_skips_rejects_and_review_errors_and_stops_at_count():
    rows = [{"tweet_id": str(i), "text": f"t{i}", "favorite_count": 7000} for i in range(6)]

    def review(text):
        if text == "t0":
            return False, "thread_hook"
        if text == "t1":
            raise RuntimeError("api down")
        return True, "complete"

    with (
        patch("cron.substack_cron.select_bank_content_with_likes", return_value=rows),
        patch("cron.substack_cron.is_postable_bank_post", side_effect=review),
    ):
        picked = pick_tweets(3, 6000, set())

    assert [r["tweet_id"] for r in picked] == ["2", "3", "4"]


def test_pick_nothing_needed_does_not_read_the_bank():
    with patch("cron.substack_cron.select_bank_content_with_likes") as select:
        assert pick_tweets(0, 6000, set()) == []
    select.assert_not_called()
