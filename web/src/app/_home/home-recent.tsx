"use client";

import Link from "next/link";
import { ChevronRight, MessageSquare } from "lucide-react";
import { cn } from "@/lib/cn";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { RelativeTime } from "@/components/product/relative-time";
import { capabilityMeta, SectionHeading } from "@/components/product/readiness";
import { CAPTION_META, CAPTION_TITLE, MediaTile } from "./home-media-tile";
import { useEffect, useState } from "react";
import { makingPrompt, makingRisk, type MakingKind as HomeMakingKind, type RecentItem } from "./home-model";
import { readMade, type HomeMade } from "./handoff";
import { useViewer } from "@/components/shell/session";
import { useNow } from "@/components/jobs/job-card";
import type { LongJob } from "@/components/jobs/job-notices";
import { jobView, madeNoun, openJobHref, tileWords, usualWords } from "@/components/jobs/job-view";
import { workNoun } from "@/components/jobs/sent-work";
import { useActiveJobs } from "@/components/jobs/use-active-jobs";
import type { CapabilityView } from "@/lib/capability-state";

/** Six tiles on a wide screen and four beside the owner's panel. A phone shows the first four. */
const WIDE_SHOWN = 6;
const OWNER_SHOWN = 4;
/**
 * From 1024 px the grid has one column per tile, so five or six tiles fill Home's column with no gap at
 * its end. Fewer than four tiles keep four columns, so one tile does not stretch across the page.
 */
const WIDE_COLUMNS = ["", "lg:grid-cols-4", "lg:grid-cols-4", "lg:grid-cols-4", "lg:grid-cols-4", "lg:grid-cols-5", "lg:grid-cols-6"];
const GRID = "grid grid-cols-2 gap-x-3 gap-y-5 sm:grid-cols-3 xl:gap-x-4";
/** Four tiles beside the owner's panel, the same size as a member's six across the full column. */
const GRID_OWNER = "grid grid-cols-2 gap-x-3 gap-y-5 sm:grid-cols-4 xl:gap-x-4";
const PHONE_BEYOND_FOUR = "max-sm:hidden";

type Making = Extract<RecentItem, { kind: "making" }>;

/** Skeletons at the size of the tiles, so the page does not move when they fill. */
export function RecentLoading() {
  return (
    <div role="status" aria-label="Loading recent work" aria-busy="true" className={cn(GRID, WIDE_COLUMNS[WIDE_SHOWN])}>
      {[0, 1, 2, 3, 4, 5].map((item) => (
        <div key={item} className={cn(item >= 4 && "max-sm:hidden")}>
          <Skeleton className="rounded-media aspect-square w-full motion-reduce:animate-none" />
          <Skeleton className="mt-2 h-4 w-4/5 motion-reduce:animate-none" />
        </div>
      ))}
    </div>
  );
}

/** The capability key whose glyph and hue a running make wears. */
const MAKING_CAPABILITY: Record<HomeMakingKind, string> = { image: "image", video: "video", audio: "speech" };

/**
 * A make that is not finished: its tile first, with the words it was started with (when this tab started it) and how
 * it is doing, then the result. The bar is there only for a real reading of how far it is.
 */
function MakingTileView({
  item,
  job,
  risk,
  prompt,
  className,
}: {
  item: Making;
  /** Its job, when the shell has seen it. */
  job: LongJob | undefined;
  risk: string | null;
  prompt: string | null;
  className?: string;
}) {
  const viewer = useViewer();
  const view = job ? jobView(job, item.typicalSeconds) : null;
  const now = useNow(view?.makingSince != null);
  const making = item.making as HomeMakingKind;
  const { title: copy, line } = tileWords(view, job ? workNoun(viewer.id, job) : madeNoun(making), now);
  const progress = view?.progress ?? null;
  const state = view?.stopping ? "stopping" : view?.state === "waiting" ? "waiting its turn" : null;
  const moving = view?.state !== "waiting" && "animate-pulse motion-reduce:animate-none";
  const { icon: Icon, tone, tint } = capabilityMeta(MAKING_CAPABILITY[making]);
  return (
    <li className={cn("group relative flex min-w-0 flex-col", className)} data-slot="recent-tile" data-making="true">
      <div
        role="status"
        aria-label={state ? `${copy}: ${state}` : copy}
        className={cn(
          "bg-muted rounded-media relative flex aspect-square w-full overflow-hidden",
          prompt ? "flex-col p-4" : "items-center justify-center",
        )}
      >
        {prompt ? (
          <>
            <Icon aria-hidden="true" className={cn("size-4 shrink-0", moving, tone)} />
            <p className="text-foreground text-label mt-3 line-clamp-3 font-normal">{prompt}</p>
          </>
        ) : (
          <span className={cn("flex size-12 items-center justify-center rounded-full", tint)}>
            <Icon aria-hidden="true" className={cn("size-6", moving, tone)} />
          </span>
        )}
        {progress !== null ? (
          <div
            role="progressbar"
            aria-label={`${copy} progress`}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(progress)}
            className="bg-border absolute inset-x-3 bottom-3 h-1 overflow-hidden rounded-full"
          >
            <div className="bg-foreground/70 h-full rounded-full" style={{ width: `${Math.round(progress)}%` }} />
          </div>
        ) : null}
      </div>
      <p className={CAPTION_TITLE}>
        {item.jobId ? (
          // The link covers the tile. The state of the tile stays outside it, so it is read out as before.
          <Link prefetch={false} href={openJobHref(item.jobId)} className="group-hover:underline after:absolute after:inset-0">
            {copy}
          </Link>
        ) : copy}
      </p>
      {risk ? <p className="text-warning text-badge mt-0.5">{risk}</p> : null}
      <p className={CAPTION_META}>{view ? line : (usualWords(item.typicalSeconds) ?? line)}</p>
    </li>
  );
}

/**
 * A conversation whose body request history kept. The face holds the person's own words, so the caption
 * names the kind instead of repeating them. It opens the receipt.
 */
function ChatTileView({ item, className }: { item: Extract<RecentItem, { kind: "chat" }>; className?: string }) {
  const { chat } = item;
  return (
    <li className={cn("flex min-w-0 flex-col", className)} data-slot="recent-tile">
      <Link
        prefetch={false}
        href={`/usage/?receipt=${encodeURIComponent(chat.request_id)}`}
        className="group flex min-h-0 min-w-0 flex-1 flex-col"
      >
        <div className="bg-muted group-hover:bg-accent rounded-media flex aspect-square w-full flex-col overflow-hidden p-4 transition-colors duration-(--motion-fast)">
          <MessageSquare aria-hidden="true" className="text-capability-chat size-4 shrink-0" />
          <p className="text-foreground text-label mt-3 line-clamp-3 font-normal">{chat.title}</p>
        </div>
        <span className="flex min-h-0 min-w-0 flex-1 flex-col">
          <span className={CAPTION_TITLE}>Chat</span>
          <span className={CAPTION_META}>
            <RelativeTime ts={chat.created_at} fallback="" />
          </span>
        </span>
      </Link>
    </li>
  );
}

/**
 * The person's recent work: makes still running, then finished pictures, audio and video, then
 * conversations, newest first. Six tiles on a wide screen, four beside the owner's panel and on a
 * phone. A failed media read says so here and leaves the composer working.
 */
export function Recent({
  items,
  views,
  owner,
  mediaState,
  onRetry,
  retrying,
}: {
  items: RecentItem[];
  /** Each capability's state, so a make on a capability that is not working says so. */
  views: CapabilityView[];
  owner: boolean;
  mediaState: "pending" | "error" | "ready";
  onRetry: () => void;
  retrying: boolean;
}) {
  const shown = items.slice(0, owner ? OWNER_SHOWN : WIDE_SHOWN);
  // Read after mount: sessionStorage is the browser's, and the first render must match the server's.
  const [made, setMade] = useState<HomeMade[]>([]);
  useEffect(() => setMade(readMade()), []);
  const jobs = useActiveJobs();
  return (
    <section aria-labelledby="recent-heading">
      <SectionHeading
        id="recent-heading"
        title="Recent"
        action={
          <Link
            prefetch={false}
            className="text-link text-meta inline-flex items-center gap-0.5 font-medium underline-offset-4 hover:underline max-sm:min-h-11"
            href="/library/"
          >
            Library
            <ChevronRight aria-hidden="true" className="size-4" />
          </Link>
        }
      />
      {!items.length && mediaState === "pending" ? <RecentLoading /> : null}
      {!items.length && mediaState === "error" ? (
        <div className="rounded-control bg-card flex flex-wrap items-center justify-between gap-3 border p-3">
          <p className="text-meta" role="alert">
            Couldn’t load your recent work.
          </p>
          <Button variant="outline" size="sm" onClick={onRetry} disabled={retrying}>
            Try again
          </Button>
        </div>
      ) : null}
      {items.length ? (
        <>
          {mediaState === "error" ? (
            <div className="text-meta mb-3 flex flex-wrap items-center gap-3">
              <span role="alert">Some recent work didn’t load.</span>
              <Button variant="outline" size="sm" onClick={onRetry} disabled={retrying}>
                Try again
              </Button>
            </div>
          ) : null}
          <ul aria-label="Recent work" className={owner ? GRID_OWNER : cn(GRID, WIDE_COLUMNS[shown.length])}>
            {shown.map((item, index) => {
              const className = index >= 4 ? PHONE_BEYOND_FOUR : undefined;
              if (item.kind === "making")
                return (
                  <MakingTileView
                    key={item.key}
                    item={item}
                    job={item.jobId ? jobs.get(item.jobId) : undefined}
                    risk={makingRisk(item, views)}
                    prompt={makingPrompt(item, made)}
                    className={className}
                  />
                );
              if (item.kind === "chat")
                return <ChatTileView key={item.key} item={item} className={className} />;
              return <MediaTile key={item.key} creation={item.asset} className={className} />;
            })}
          </ul>
        </>
      ) : null}
    </section>
  );
}
