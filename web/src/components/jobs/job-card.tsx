"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { Clock3 } from "lucide-react";
import { ErrorState } from "@/components/product/error-state";
import { COULD_NOT_MAKE, MUCH_LONGER, MUCH_LONGER_AFTER_S, UNKNOWN_REASON } from "@/lib/failure-words";
import { Spinner } from "@/components/ui/spinner";
import { useKeptWork } from "@/lib/unsaved-work";
import type { LongJob } from "./job-notices";
import { jobView, type JobView, KEEPS_GOING, soFarWords, usualWords, waitingWords } from "./job-view";
import { useWatchedJob } from "./use-watched-job";

/** Now, in epoch seconds, each second while `active`. */
export function useNow(active: boolean) {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!active) return;
    setNow(Date.now() / 1000);
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1_000);
    return () => window.clearInterval(timer);
  }, [active]);
  return now;
}

/**
 * Work the gateway accepted, from its place in the queue to its end. It looks for itself; the person never has to ask.
 * The finished thing is drawn by the screen that shows the card: `onEnded` tells it once, with the last answer.
 */
export function JobCard({
  job: first,
  noun,
  typicalSeconds,
  readWithKey,
  onEnded,
  onTryAgain,
  onEdit,
}: {
  /** The answer that accepted the work. */
  job: LongJob;
  /** What it makes: "video", "song". */
  noun: string;
  typicalSeconds?: number | null;
  readWithKey?: (signal?: AbortSignal) => Promise<LongJob>;
  onEnded: (job: LongJob, done: boolean) => void;
  /** Sends the same request again. */
  onTryAgain: () => void;
  /** Takes the person to the form, when the same request cannot work. */
  onEdit: () => void;
}) {
  const { job, ended, gone, unreachable, temporaryReason } = useWatchedJob(first, readWithKey);
  const view = jobView(job, typicalSeconds);
  useKeptWork(ended || gone ? null : noun);
  const onEndedRef = useRef(onEnded);
  useEffect(() => {
    onEndedRef.current = onEnded;
  }, [onEnded]);
  const told = useRef<string | null>(null);
  useEffect(() => {
    if (!ended || told.current === job.job_id) return;
    told.current = job.job_id;
    onEndedRef.current(job, view.state === "done");
  }, [ended, job, view.state]);

  if (view.state === "failed" || view.state === "canceled") {
    return (
      <ErrorState
        heading={view.state === "failed" ? COULD_NOT_MAKE : "This was canceled"}
        message={
          view.state === "failed"
            ? (view.reason ?? (view.sameCanWork ? UNKNOWN_REASON : UNKNOWN_REASON.replace(/ Try again\.$/, "")))
            : "Your words are still here."
        }
        severity={view.state === "failed" ? "critical" : "info"}
        action={
          view.sameCanWork
            ? { label: "Try again", onClick: onTryAgain }
            : { label: "Edit and run again", onClick: onEdit }
        }
      />
    );
  }
  if (gone) {
    return (
      <ErrorState
        heading="We lost sight of this"
        message="It may have finished. Look in your Library; if it isn’t there, try again."
        severity="attention"
        action={{ label: "Open Library", href: "/library/" }}
      />
    );
  }
  if (view.state === "done") {
    return <Line icon={<Spinner className="mt-0.5 size-4 shrink-0" />} words={`Your ${noun} is ready. Loading it here.`} />;
  }
  return <JobProgress view={view} noun={noun} unreachable={unreachable} temporaryReason={temporaryReason} />;
}

/** How work that has not ended is doing: its place, or the time it has taken so far. */
export function JobProgress({ view, noun, unreachable, temporaryReason }: { view: JobView; noun: string; unreachable: boolean; temporaryReason?: string | null }) {
  const now = useNow(view.makingSince !== null);
  if (view.stopping) {
    return <Line icon={<Spinner className="mt-0.5 size-4 shrink-0" />} words={`Stopping your ${noun}.`} />;
  }
  const soFarSeconds = view.makingSince === null ? 0 : now - view.makingSince;
  if (soFarSeconds > Math.max(MUCH_LONGER_AFTER_S, 2 * (view.typicalSeconds ?? 0))) {
    return <Line icon={<Spinner className="mt-0.5 size-4 shrink-0" />} words={MUCH_LONGER} />;
  }
  const waiting = view.state === "waiting";
  const usual = usualWords(view.typicalSeconds);
  const soFar = soFarWords(view.makingSince, now);
  return (
    <Line
      icon={
        waiting ? (
          <Clock3 aria-hidden="true" className="text-muted-foreground mt-0.5 size-4 shrink-0" />
        ) : (
          <Spinner className="mt-0.5 size-4 shrink-0" />
        )
      }
      words={
        waiting ? (
          waitingWords(view.ahead)
        ) : (
          <>
            Making your {noun}.{usual || soFar ? " " : ""}
            {usual}
            {usual && !soFar ? "." : null}
            {/* The time changes each second. A screen reader reads it when the person goes there, never by itself. */}
            {soFar ? <span aria-live="off" className="tabular-nums">{usual ? "; " : ""}{soFar}.</span> : null}
          </>
        )
      }
      note={
        <>
          {KEEPS_GOING}
          {temporaryReason ? ` ${temporaryReason}` : ""}
          {unreachable ? " We can’t see how it is doing right now. This page looks again by itself." : ""}
        </>
      }
    />
  );
}

function Line({ icon, words, note }: { icon: ReactNode; words: ReactNode; note?: ReactNode }) {
  return (
    <div className="bg-muted rounded-control flex items-start gap-3 p-3">
      {icon}
      <div className="min-w-0">
        <p className="text-meta font-medium">{words}</p>
        {note ? <p className="text-muted-foreground text-meta">{note}</p> : null}
      </div>
    </div>
  );
}
