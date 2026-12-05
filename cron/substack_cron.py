"""
Substack cron job entry point.

Once a day, queues three high-performing tweets as Substack Notes through
Buffer. Buffer's channel has three posting times a day, so the three land
spread across the day.

  Phase 0 - SOURCE (job_type 'content_bank'): pick unposted tweets with at
            least SUBSTACK_MIN_LIKES likes from the tweet_bank table (which the
            threads cron keeps growing from X), review each one for
            completeness, and insert them as scheduled posts.
  Phase 1 - PUBLISH (job_type 'post'): the shared scheduler claims each
            schedule atomically and hands it to Buffer.

Env vars:
  SUBSTACK_MIN_LIKES  — optional, default 6000
  SUBSTACK_DRY_RUN    — optional, "1" = print the picks; no DB writes, no sends

Run manually: python -m cron.substack_cron
"""

import logging
import os
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from core.bank_post_reviewer import is_postable_bank_post
from core.content_sources import select_bank_content_with_likes
from core.database import (
    insert_post,
    insert_schedule,
    list_post_captions,
    list_post_statuses_since,
    log_cron_finish,
    log_cron_start,
    post_caption_exists,
)
from core.env_diag import log_env_diagnostics
from core.models import Post
from core.scheduler import process_due_posts
from platforms.substack import Substack

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

# Matches the three daily posting times on the Buffer Substack channel.
POSTS_PER_DAY = 3
DEFAULT_MIN_LIKES = 6000
# "Today" is judged in the Buffer channel's timezone.
CHANNEL_TZ = ZoneInfo("America/Los_Angeles")


def _start_of_today() -> datetime:
    """Midnight today in the channel's timezone, as an aware datetime."""
    return datetime.now(CHANNEL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)


def pick_tweets(count: int, min_likes: int, already_used: set[str]) -> list[dict]:
    """Return up to `count` unposted bank tweets that pass the review.

    The bank holds tweets without their replies, so a "7 ways to..." hook would
    ship with no payoff — is_postable_bank_post rejects those (and links,
    retweets, truncated text). If the review itself errors we skip the tweet
    rather than publish something unchecked.
    """
    if count <= 0:
        return []

    # Ask for the whole qualifying pool (shuffled) so rejects never leave us
    # short; the loop stops as soon as we have enough.
    candidates = select_bank_content_with_likes(
        count=100_000, min_likes=min_likes, already_used=already_used
    )

    picked: list[dict] = []
    for row in candidates:
        try:
            keep, reason = is_postable_bank_post(row["text"])
        except Exception as review_err:
            logger.warning(
                "Review failed for tweet %s — skipping: %s",
                row["tweet_id"], type(review_err).__name__,
            )
            continue
        if not keep:
            logger.info("Rejected tweet %s (%s)", row["tweet_id"], reason)
            continue
        picked.append(row)
        if len(picked) == count:
            break
    return picked


def main() -> None:
    log_env_diagnostics(
        "substack-cron",
        required=[
            "SUPABASE_URL",
            "SUPABASE_SERVICE_KEY",
            "BUFFER_ACCESS_TOKEN",
            "ANTHROPIC_API_KEY",
        ],
        optional=["SUBSTACK_MIN_LIKES", "SUBSTACK_DRY_RUN"],
    )
    min_likes = int(os.environ.get("SUBSTACK_MIN_LIKES") or DEFAULT_MIN_LIKES)

    if os.environ.get("SUBSTACK_DRY_RUN") == "1":
        # Deliberately touches neither cron_runs nor posts.
        for row in pick_tweets(POSTS_PER_DAY, min_likes, already_used=set()):
            logger.info("DRY RUN pick (%s likes): %s", row["favorite_count"], row["text"])
        return

    client = Substack()

    # ── Phase 0: source ─────────────────────────────────────────────────
    run_id = log_cron_start(platform="substack", job_type="content_bank")
    try:
        # Only top up to three per day, so a re-run (or a double-click on the
        # dashboard's Run button) can't queue a second batch, while a run after
        # a partial failure still fills the gap.
        already_today = len(
            [
                s for s in list_post_statuses_since("substack", _start_of_today())
                if s not in ("failed", "buffer_error")
            ]
        )
        need = max(POSTS_PER_DAY - already_today, 0)
        picked = pick_tweets(need, min_likes, list_post_captions("substack"))

        sourced = 0
        now = datetime.now(timezone.utc)
        for row in picked:
            # Defense in depth against a concurrent writer; the partial unique
            # index on (platform, md5(caption)) is the final backstop.
            if post_caption_exists("substack", row["text"]):
                continue
            post = Post(
                platform="substack",
                caption=row["text"],
                status="scheduled",
                metadata={
                    "source": "bank",
                    "tweet_id": str(row["tweet_id"]),
                    "favorite_count": row["favorite_count"],
                },
            )
            insert_schedule(insert_post(post), now)
            sourced += 1

        short = sourced < need
        log_cron_finish(
            run_id,
            status="failed" if short else "success",
            posts_processed=sourced,
            error_message=(
                f"Only found {sourced} of {need} postable tweets with >= {min_likes} likes"
                if short else None
            ),
        )
        logger.info("Sourcing complete: %d new posts (%d already queued today)",
                    sourced, already_today)
    except Exception as e:
        logger.error("Sourcing failed: %s", client.sanitize_error(e))
        log_cron_finish(run_id, status="failed", error_message=str(e))

    # ── Phase 1: publish ────────────────────────────────────────────────
    # Runs even if sourcing failed, so already-scheduled posts still go out.
    run_id = log_cron_start(platform="substack", job_type="post")
    try:
        processed = process_due_posts(client, "substack")

        # process_due_posts swallows per-post errors, so check the outcome: a
        # day that handed Buffer fewer than three posts must show as failed.
        delivered = len(
            [
                s for s in list_post_statuses_since("substack", _start_of_today())
                if s in ("sent_to_buffer", "published")
            ]
        )
        ok = delivered >= POSTS_PER_DAY
        log_cron_finish(
            run_id,
            status="success" if ok else "failed",
            posts_processed=processed,
            error_message=None if ok else f"Only {delivered} of {POSTS_PER_DAY} posts reached Buffer today",
        )
        logger.info("Posting complete: %d processed, %d delivered today", processed, delivered)
    except Exception as e:
        logger.error("Posting failed: %s", client.sanitize_error(e))
        log_cron_finish(run_id, status="failed", error_message=str(e))
        sys.exit(1)

    if not ok:
        # Non-zero exit so Render and the dashboard button report the miss.
        sys.exit(1)


if __name__ == "__main__":
    main()
