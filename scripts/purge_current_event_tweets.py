"""One-time cleanup: remove current-event tweets already sitting in tweet_bank.

core/tweet_filter.is_current_event_tweet now stops news-reaction tweets
("RIP Warren Buffett. End of an era…") from ENTERING the bank, but rows
banked before that rule existed are still there — and the bank pickers
(Threads bank, Instagram carousel/solo, tweet-reel-bank, Pinterest) draw
from it at random with no further check. This script runs the same
classifier over every existing row and deletes the ones it flags.

Usage (needs SUPABASE_URL, SUPABASE_SERVICE_KEY, ANTHROPIC_API_KEY):

    python scripts/purge_current_event_tweets.py            # dry run: list only
    python scripts/purge_current_event_tweets.py --delete   # actually delete

Dry run is the default on purpose — read the list before deleting. One
Claude call per bank row, so a full pass takes a while and costs a few
dollars; rows are judged sequentially to stay well inside rate limits.
"""

from __future__ import annotations

import logging
import os
import sys

from core.content_sources import _fetch_bank_rows
from core.database import get_client
from core.tweet_filter import is_current_event_tweet

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def main() -> None:
    delete = "--delete" in sys.argv[1:]

    # is_current_event_tweet degrades to regex-only without a key (so crons
    # keep running). For a cleanup pass that would look like "bank is clean"
    # when it was never really checked — so refuse to run instead.
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is required for the purge (regex alone would miss most rows)")

    rows = _fetch_bank_rows()
    logger.info("Checking %d bank rows (%s)", len(rows), "DELETE mode" if delete else "dry run")

    flagged: list[dict] = []
    errors = 0
    for i, row in enumerate(rows, 1):
        try:
            if is_current_event_tweet(row["text"]):
                flagged.append(row)
                logger.info("FLAGGED %s: %s", row["tweet_id"], row["text"].replace("\n", " ")[:160])
        except Exception as e:
            # Leave the row alone on a judge error — never delete on a guess.
            errors += 1
            logger.warning("Check failed for %s — leaving it: %s", row["tweet_id"], e)
        if i % 250 == 0:
            logger.info("…%d/%d checked, %d flagged so far", i, len(rows), len(flagged))

    if delete and flagged:
        client = get_client()
        ids = [r["tweet_id"] for r in flagged]
        # Chunked so the IN (...) filter stays inside PostgREST's URL limit.
        for start in range(0, len(ids), 100):
            client.table("tweet_bank").delete().in_("tweet_id", ids[start:start + 100]).execute()

    logger.info(
        "Done: %d flagged, %d check errors, %s",
        len(flagged), errors,
        f"{len(flagged)} deleted" if delete else "nothing deleted (dry run — pass --delete)",
    )


if __name__ == "__main__":
    main()
