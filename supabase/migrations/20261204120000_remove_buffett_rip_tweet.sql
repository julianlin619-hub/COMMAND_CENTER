-- Remove the "RIP Warren Buffett. End of an era. You will be missed." tweet
-- from the tweet bank.
--
-- Why: the daily bank sync (core/content_sources.add_tweets_to_bank) banked
-- it like any other tweet, and every bank picker (Threads bank, Instagram
-- carousel / solo, tweet-reel-bank, Pinterest) draws from tweet_bank at
-- random forever — so this condolence post would keep resurfacing months
-- after the news. New current-event tweets are now blocked at the door by
-- core/tweet_filter.is_current_event_tweet; this cleans up the one that is
-- already in. (scripts/purge_current_event_tweets.py sweeps the rest of the
-- bank for others like it.)
--
-- Matched on text because the tweet id isn't known here. ILIKE with a
-- prefix + '%' tolerates trailing whitespace / punctuation differences in
-- how the scraper stored it. Safe to re-run: deleting zero rows is a no-op.
--
-- Deliberately does NOT touch the posts table: rows there with this caption
-- are what the per-platform dedup (post_caption_exists) reads, so keeping
-- them is what stops the tweet being picked up again on those platforms.

DELETE FROM tweet_bank
WHERE text ILIKE 'RIP Warren Buffett%';
