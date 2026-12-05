-- Substack platform: enum addition.
--
-- The substack-notes cron (cron/substack_cron.py) inserts posts and cron_runs
-- rows with platform='substack'; without this enum value those inserts fail
-- with "invalid input value for enum platform_enum".
--
-- Isolated in its own migration on purpose: Postgres forbids USING a new enum
-- value inside the same transaction that ADDs it. IF NOT EXISTS keeps re-runs
-- safe.
ALTER TYPE platform_enum ADD VALUE IF NOT EXISTS 'substack';
