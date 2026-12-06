"""
Pinterest bank cron entry point.

Once a day, pins PINS_PER_DAY (5) tweets from the tweet_bank to the
Pinterest board through Buffer. This is separate from the Pinterest leg
inside the tweet-reel-* crons (which pins whatever card that cron happened
to render, 1-2 a day): this one exists to drain the bank of tweets that
have never been pinned, best-performing first.

  Step 1 - PICK:   bank tweets >= PINTEREST_MIN_LIKES, most-liked first,
                   skipping anything already on Pinterest.
  Step 2 - RENDER: one /api/content-gen/generate call for the batch (the
                   1080x1080 'facebook' PNG, same bytes the cron legs ship).
  Step 3 - SEND:   send_leg() per tweet — insert posts row, proxy URL,
                   Buffer send, stamp replay payload. Sequential on purpose;
                   the partial unique index on (platform, md5(caption)) is
                   what stops a double-pin if two runs ever overlap.

Env vars:
  PINTEREST_MIN_LIKES  — optional, default 4000
  PINTEREST_BOARD_NAME — optional, default "Business Tactics"
  PINTEREST_DRY_RUN    — optional, "1" = print the picks; no render, no sends

Run manually: python -m cron.pinterest_bank_cron
"""

import logging
import os
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from core.buffer import get_channel_id, get_pinterest_board_service_id
from core.content_sources import select_bank_content_with_likes
from core.database import get_client, list_post_captions, log_cron_finish, log_cron_start
from core.env_diag import log_env_diagnostics
from core.text_utils import normalize_tweet_text
from cron._tweet_card_legs import (
    PINTEREST_CAPTION_LIMIT,
    pinterest_board_name,
    render_extra_platforms,
    send_leg,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)
# httpx logs every request URL at INFO, which includes the Supabase host.
logging.getLogger("httpx").setLevel(logging.WARNING)

PINS_PER_DAY = 5
DEFAULT_MIN_LIKES = 4000
# Tags our rows so the "already did today's batch" check below only counts
# this cron's pins, not the 1-2 the tweet-reel-* crons pin every morning.
SOURCE_TAG = "pinterest_bank_daily"
# Spacing between Buffer sends. Five sends is far under Buffer's rate
# window; a short pause is just politeness.
INTER_SEND_SLEEP_SECONDS = 3.0
# "Today" is judged in the Buffer channel's timezone.
CHANNEL_TZ = ZoneInfo("America/Los_Angeles")


def _pinned_today() -> int:
    """How many pins this cron already queued today (failed sends don't count).

    Lets a re-run (or a double-click on the dashboard's Run button) top up
    to PINS_PER_DAY instead of queueing a second batch, while a run after a
    partial failure still fills the gap.
    """
    start = datetime.now(CHANNEL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (
        get_client()
        .table("posts")
        .select("id")
        .eq("platform", "pinterest")
        .eq("metadata->>source", SOURCE_TAG)
        .not_.in_("status", ["failed", "buffer_error"])
        .gte("created_at", start.isoformat())
        .execute()
        .data
        or []
    )
    return len(rows)


def pick_tweets(count: int, min_likes: int) -> list[dict]:
    """Up to `count` most-liked bank tweets that aren't on Pinterest yet.

    Dedup compares normalized text (t.co links stripped, spacing fixed)
    because that is exactly what send_leg stores as posts.caption. The bank
    can hold the same text under two tweet ids, so we also dedup within the
    pick. Most-liked first (not random) keeps the pick deterministic: the
    best remaining tweets go out first, and a re-run never re-picks one.
    """
    if count <= 0:
        return []
    pinned = list_post_captions("pinterest")
    # sys.maxsize: the reader shuffles then slices to `count`, so ask for
    # everything and impose our own order afterwards.
    rows = select_bank_content_with_likes(count=sys.maxsize, min_likes=min_likes)
    rows.sort(key=lambda r: r["favorite_count"], reverse=True)

    picks: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        text = normalize_tweet_text(row["text"])
        if not text or text in pinned or text in seen:
            continue
        seen.add(text)
        picks.append({
            "tweet_id": str(row["tweet_id"]),
            "text": text,
            "favorite_count": row["favorite_count"],
        })
        if len(picks) == count:
            break
    return picks


def main() -> None:
    log_env_diagnostics(
        "pinterest-bank-cron",
        required=[
            "SUPABASE_URL",
            "SUPABASE_SERVICE_KEY",
            "BUFFER_ACCESS_TOKEN",
            "BUFFER_ORG_ID",
            "DASHBOARD_URL",
            "CRON_SECRET",
        ],
        optional=["PINTEREST_MIN_LIKES", "PINTEREST_BOARD_NAME", "PINTEREST_DRY_RUN"],
    )
    min_likes = int(os.environ.get("PINTEREST_MIN_LIKES") or DEFAULT_MIN_LIKES)

    if os.environ.get("PINTEREST_DRY_RUN") == "1":
        # Deliberately touches neither cron_runs nor posts.
        for p in pick_tweets(PINS_PER_DAY, min_likes):
            logger.info("DRY RUN pick (%s likes): %s", p["favorite_count"], p["text"])
        return

    run_id = log_cron_start(platform="pinterest", job_type="post")
    try:
        need = max(PINS_PER_DAY - _pinned_today(), 0)
        picks = pick_tweets(need, min_likes)
        if not picks:
            # need == 0 is a normal re-run; need > 0 with no picks means the
            # bank is exhausted at this floor, which should be visible.
            exhausted = need > 0
            log_cron_finish(
                run_id,
                status="failed" if exhausted else "success",
                posts_processed=0,
                error_message=f"No unpinned bank tweets with >= {min_likes} likes" if exhausted else None,
            )
            logger.info("Nothing to pin (need=%d)", need)
            if exhausted:
                sys.exit(1)
            return

        # Resolve channel + board before rendering so a typo'd board name
        # or disconnected channel fails before any render work is spent.
        channel_id = get_channel_id(service="pinterest")
        board_service_id = get_pinterest_board_service_id(pinterest_board_name())

        rendered = render_extra_platforms(
            dashboard_url=os.environ["DASHBOARD_URL"],
            cron_secret=os.environ["CRON_SECRET"],
            tweets=[{"id": p["tweet_id"], "text": p["text"]} for p in picks],
        )["facebook"]

        sent = 0
        for p in picks:
            storage_path = rendered.get(p["tweet_id"])
            if not storage_path:
                logger.warning("No render for tweet %s — skipping", p["tweet_id"])
                continue
            result = send_leg(
                platform="pinterest",
                channel_id=channel_id,
                storage_path=storage_path,
                caption=p["text"],
                source_tag=SOURCE_TAG,
                # Pin description = tweet text (pins live in search; a blank
                # description is undiscoverable). Same rule as the cron leg.
                buffer_body=p["text"],
                extra_send_kwargs={
                    "pinterest": {"boardServiceId": board_service_id},
                    "caption_limit": PINTEREST_CAPTION_LIMIT,
                },
            )
            if result["status"] == "sent":
                sent += 1
            elif result["status"] != "duplicate":
                logger.error("Send failed (%s) for tweet %s", result["status"], p["tweet_id"])
            time.sleep(INTER_SEND_SLEEP_SECONDS)

        short = sent < len(picks)
        log_cron_finish(
            run_id,
            status="failed" if short else "success",
            posts_processed=sent,
            error_message=f"Only {sent} of {len(picks)} pins reached Buffer" if short else None,
        )
        logger.info("Pinterest bank cron: %d of %d pins queued", sent, len(picks))
        if short:
            sys.exit(1)
    except SystemExit:
        raise
    except Exception as e:
        # Errors here come from Buffer/Supabase/dashboard calls; log only the
        # type so a token embedded in an exception message can't reach logs.
        logger.error("Pinterest bank cron failed: %s", type(e).__name__)
        log_cron_finish(run_id, status="failed", error_message=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
