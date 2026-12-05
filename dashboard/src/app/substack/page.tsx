/**
 * Substack Notes — Detail Page
 *
 * Single pathway: three high-performing tweets from the tweet bank, queued
 * daily on the Substack Buffer channel by cron/substack_cron.py.
 */

import { getSupabaseClient } from "@/lib/supabase";
import { AppShell } from "@/components/app-shell";
import { PlatformIcon } from "@/components/platform-icon";
import { PathwayCard, type PathwayLastRun } from "@/components/pathway-card";
import { DetailPageHeader } from "@/components/command-center/detail-page-header";

export const dynamic = "force-dynamic";

async function getLatestRun(): Promise<PathwayLastRun | null> {
  const supabase = getSupabaseClient();
  // The cron logs two phases per run (content_bank, then post).
  const { data } = await supabase
    .from("cron_runs")
    .select("job_type, status, started_at, posts_processed")
    .eq("platform", "substack")
    .order("started_at", { ascending: false })
    .limit(2);
  const row = data?.[0];
  if (!row) return null;
  return {
    status: row.status as PathwayLastRun["status"],
    startedAt: row.started_at as string,
    // Only the publish phase's count means "posts handed to Buffer".
    count: row.job_type === "post" ? (row.posts_processed as number | null) : null,
  };
}

export default async function SubstackPage() {
  const lastRun = await getLatestRun();

  return (
    <AppShell>
      <div className="cc-reveal">
        <DetailPageHeader
          icon={<PlatformIcon platform="substack" className="size-8" />}
          eyebrow="Written · Substack"
          title="Substack Notes"
          subtitle="Three high-performing tweets, every day"
        />
      </div>

      <div
        className="cc-reveal cc-surface mb-5 mt-7 px-5 py-4 text-xs text-white/65"
        style={{ animationDelay: "0.06s" }}
      >
        <div className="flex flex-wrap gap-x-6 gap-y-1.5">
          <span>
            <span className="font-mono uppercase tracking-[0.14em] text-white/40">
              Schedule
            </span>{" "}
            <span className="font-mono tabular">Daily · 10:00 UTC</span>
          </span>
          <span>
            <span className="font-mono uppercase tracking-[0.14em] text-white/40">
              Posts at
            </span>{" "}
            <span className="font-mono tabular">6am · 12pm · 6pm Pacific</span>
          </span>
          <span>
            <span className="font-mono uppercase tracking-[0.14em] text-white/40">
              Channel
            </span>{" "}
            <span className="font-mono">Buffer · Substack (Alex Hormozi)</span>
          </span>
        </div>
        <p className="mt-2.5 text-white/45">
          Posting times come from the channel&apos;s queue settings in Buffer. Dedup
          by text against <code className="font-mono">substack</code> posts. A
          re-run on the same day only fills in what is missing from the three.
        </p>
      </div>

      <div className="cc-reveal" style={{ animationDelay: "0.12s" }}>
        <PathwayCard
          title="X Bank → Substack"
          steps={[
            "Pick random unposted tweets with 6,000+ likes from the tweet_bank table (configurable via SUBSTACK_MIN_LIKES)",
            "Skip incomplete hooks, links and retweets (Claude completeness review)",
            "Insert up to 3 as scheduled substack posts",
            "Queue each to the Buffer Substack channel as a text Note",
          ]}
          actions={[{ url: "/api/cron/run", body: { job: "substack-cron" } }]}
          lastRun={lastRun}
        />
      </div>
    </AppShell>
  );
}
