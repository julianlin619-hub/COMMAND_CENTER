"""
Threads cron job entry point.

This is a "cron job" -- a scheduled background task that runs automatically on a
timer (every 4 hours via Render's cron scheduler). It is NOT triggered by a user
clicking something in the dashboard. Instead, Render runs this script on a fixed
schedule, like an alarm clock that goes off every 4 hours.

The dashboard and this cron job never talk to each other directly. They communicate
through the Supabase database: the dashboard writes posts/schedules into the DB,
and this cron job reads them out and publishes them to Threads.

This script does two things each time it runs:
  Phase 0 - SOURCE: Pull new content from external sources (Apify tweet scraping
            and a pre-written content bank CSV). Creates scheduled posts in Supabase
            so Phase 1 can pick them up immediately. Ported from the original THREADS
            repo (github.com/julianlin619-hub/THREADS).
  Phase 1 - PUBLISH: Find posts that are due to be published and send them to Threads.

These are tracked as separate "cron runs" in the database so we can see independently
whether each phase succeeded. A failure in Phase 0 does NOT prevent Phase 1 from
running — content sourcing is best-effort, and we don't want a scraping hiccup to
block publishing of posts that are already scheduled.
"""

import logging
import os
import sys
from datetime import datetime, timezone

# Content sourcing functions (ported from the original THREADS repo)
from core.content_sources import add_tweets_to_bank, fetch_apify_tweets, select_bank_content
# LLM sanity-check: rejects bank posts that are incomplete (e.g. "7 ways to
# get rich" with no actual list) before they're inserted and queued to Buffer.
from core.bank_post_reviewer import is_postable_bank_post
# Cheap regex check: skips Apify-scraped retweets (the "RT @handle:" prefix)
# so we don't repost someone else's retweeted content to Threads.
# is_current_event_tweet drops news reactions ("RIP …", breaking news) that
# would read as stale or tone-deaf once reposted.
from core.tweet_filter import is_current_event_tweet, is_retweet
# Database helpers for tracking cron runs and storing data
from core.database import (
    insert_post,
    insert_schedule,
    list_post_captions,
    log_cron_finish,
    log_cron_start,
    post_caption_exists,
)
from core.env_diag import log_env_diagnostics
from core.models import Post
# process_due_posts handles the logic of finding posts whose scheduled time has passed
# and calling the platform client to publish them
from core.scheduler import process_due_posts
# Threads is the platform adapter -- it implements the PlatformBase interface
# (create_post, refresh_credentials, etc.)
from platforms.threads import Threads

# Set up logging so we can see what happens when this script runs.
# The format includes timestamp, log level, and logger name, which makes it
# easy to debug issues in Render's log viewer.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


def main():
    # Log env-var presence first so the UI output pane shows whether the
    # subprocess inherited every var this pipeline depends on.
    log_env_diagnostics(
        "threads-cron",
        required=[
            "SUPABASE_URL",
            "SUPABASE_SERVICE_KEY",
            "BUFFER_ACCESS_TOKEN",
            "BUFFER_THREADS_CHANNEL_ID",
        ],
        optional=[
            "APIFY_API_KEY",
            "APIFY_TWITTER_HANDLE",
            "CONTENT_BANK_COUNT",
            # LLM judges: the bank-post reviewer and the current-events
            # filter (core/tweet_filter.py). Missing -> bank posts are all
            # skipped and the current-events filter is regex-only.
            "ANTHROPIC_API_KEY",
            # Embeds new bank rows as they're scraped (add_tweets_to_bank).
            # Missing -> rows land with NULL embeddings and a later run
            # with the key self-heals them.
            "OPENAI_API_KEY",
        ],
    )

    # Create the Threads platform client. This object knows how to talk to
    # the Threads API -- publishing posts, refreshing tokens, etc.
    # (Threads uses Buffer's API — see platforms/threads.py for details.)
    client = Threads()

    # -------------------------------------------------------------------------
    # PHASE 0a: Source tweets via Apify
    # -------------------------------------------------------------------------
    # Fetches recent tweets from a Twitter account and creates scheduled posts.
    # Tracked separately from the content bank so each source has its own
    # run history and can be triggered independently from the dashboard.
    run_id = log_cron_start(platform="threads", job_type="content_apify")
    try:
        apify_sourced = 0
        now = datetime.now(timezone.utc)

        twitter_handle = os.environ.get("APIFY_TWITTER_HANDLE", "AlexHormozi")
        tweets = fetch_apify_tweets(twitter_handle, max_items=10)

        # Feed EVERY fetched tweet into the master bank (tweet_bank table)
        # so the bank grows daily instead of freezing at its last manual
        # backfill — the scrape already paid for the data. The helper does
        # its own retweet/reply filtering and dedup, and this is
        # best-effort: a bank hiccup must not cost the day's Threads posts.
        try:
            add_tweets_to_bank(tweets)
        except Exception as bank_err:
            logger.warning("Bank sync failed (non-fatal): %s", bank_err)

        apify_skipped_retweets = 0
        apify_skipped_current_events = 0
        for tweet in tweets:
            # Skip retweets — we don't want to repost someone else's retweeted
            # content to Threads. Apify returns these with an "RT @handle:"
            # prefix in the tweet body. Checked before the dedup lookup below
            # so we don't waste a DB round-trip on tweets we're dropping anyway.
            if is_retweet(tweet["text"]):
                apify_skipped_retweets += 1
                logger.info("Skipping retweet: %.80s…", tweet["text"])
                continue
            if post_caption_exists("threads", tweet["text"]):
                continue
            # Skip tweets about current events (operator rule — see
            # CURRENT_EVENT_RULE in core/tweet_filter.py). Checked after the
            # dedup lookup so already-posted tweets don't cost an LLM call.
            # On a judge error we skip the tweet rather than risk it.
            try:
                if is_current_event_tweet(tweet["text"]):
                    apify_skipped_current_events += 1
                    logger.info("Skipping current-event tweet: %.80s…", tweet["text"])
                    continue
            except Exception as filter_err:
                apify_skipped_current_events += 1
                logger.warning("Current-events check failed — skipping tweet: %s", filter_err)
                continue
            post = Post(platform="threads", caption=tweet["text"], status="scheduled")
            post_id = insert_post(post)
            insert_schedule(post_id, now)
            apify_sourced += 1

        log_cron_finish(run_id, status="success", posts_processed=apify_sourced)
        logger.info(
            "Apify sourcing complete: %d new posts (%d retweets, %d current-event tweets skipped)",
            apify_sourced, apify_skipped_retweets, apify_skipped_current_events,
        )
    except Exception as e:
        logger.error("Apify sourcing failed: %s", e, exc_info=True)
        log_cron_finish(run_id, status="failed", error_message=str(e))

    # -------------------------------------------------------------------------
    # PHASE 0b: Source from content bank
    # -------------------------------------------------------------------------
    # Picks random entries from the tweet_bank table. Tracked as its own
    # cron run so failures here don't mask Apify results (and vice versa).
    run_id = log_cron_start(platform="threads", job_type="content_bank")
    try:
        bank_sourced = 0
        now = datetime.now(timezone.utc)

        bank_count = int(os.environ.get("CONTENT_BANK_COUNT", "24"))

        # Load all already-posted threads captions up-front so the bank
        # picker filters them OUT *before* taking its random sample. The
        # previous behaviour was to pick 24 random rows from the whole CSV
        # and then skip collisions in the loop below — once the threads
        # table accumulated overlap with the bank, the actual daily yield
        # drifted below 24. Pre-filtering guarantees the random sample is
        # drawn only from unposted captions.
        #
        # Built here (after Phase 0a) so any captions just inserted by the
        # scraper are included; the bank picker won't re-pick them.
        already_used_threads = list_post_captions("threads")

        bank_items = select_bank_content(
            count=bank_count, already_used=already_used_threads
        )
        for text in bank_items:
            # Per-item dedup check kept as defense-in-depth — covers the
            # tiny race between list_post_captions() above and the insert
            # below if another writer (e.g. a manual /api/threads/bank
            # call) lands in between.
            if post_caption_exists("threads", text):
                continue

            # LLM sanity check: make sure the post is complete and self-contained
            # before queuing it. The main failure mode this catches is "hook-only"
            # posts — e.g. "7 ways to get rich" scraped from a tweet whose tips
            # only lived in the replies (which aren't in the bank). Those posts
            # would reach Threads as an unfulfilled promise with no payoff.
            # SDK errors are caught here so a flaky API key skips the post rather
            # than crashing the whole bank sourcing phase.
            try:
                keep, reason = is_postable_bank_post(text)
                if not keep:
                    logger.info("Bank post rejected by LLM review (reason=%s): %.80s…", reason, text)
                    continue
                logger.debug("Bank post passed LLM review (reason=%s): %.80s…", reason, text)
            except Exception as review_err:
                logger.warning(
                    "LLM review failed for bank post — skipping post to be safe: %s | text=%.80s…",
                    review_err, text,
                )
                continue

            post = Post(platform="threads", caption=text, status="scheduled")
            post_id = insert_post(post)
            insert_schedule(post_id, now)
            bank_sourced += 1

        log_cron_finish(run_id, status="success", posts_processed=bank_sourced)
        logger.info("Bank sourcing complete: %d new posts", bank_sourced)
    except Exception as e:
        logger.error("Bank sourcing failed: %s", e, exc_info=True)
        log_cron_finish(run_id, status="failed", error_message=str(e))

    # -------------------------------------------------------------------------
    # PHASE 1: Publish due posts
    # -------------------------------------------------------------------------
    # We log a "cron run" in the database so the dashboard can show a history
    # of when this job ran and whether it succeeded or failed.
    run_id = log_cron_start(platform="threads", job_type="post")
    try:
        try:
            client.refresh_credentials()
        except Exception as e:
            logger.error("Credential refresh failed — aborting run: %s", e, exc_info=True)
            log_cron_finish(run_id, status="failed", error_message=f"Credential refresh failed: {e}")
            sys.exit(1)

        processed = process_due_posts(client, "threads")

        log_cron_finish(run_id, status="success", posts_processed=processed)
        logger.info("Posting complete: %d posts processed", processed)
    except Exception as e:
        logger.error("Posting failed: %s", e, exc_info=True)
        log_cron_finish(run_id, status="failed", error_message=str(e))
        sys.exit(1)



# This is Python's standard entry-point guard. It means "only run main() when
# this file is executed directly (e.g., `python threads_cron.py`), NOT when it's
# imported as a module by another file." This is a Python convention that keeps
# the script from accidentally running when imported elsewhere.
if __name__ == "__main__":
    main()
