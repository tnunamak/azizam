"use client";

import Link from "next/link";
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useViewer } from "@/components/shell/session";
import { RelativeTime } from "@/components/product/relative-time";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { cancelJob } from "@/lib/file-jobs";
import { sentenceForPeople } from "@/lib/failure-words";
import { historyRecordHref } from "@/lib/request-history";
import { useDismissFailures } from "./dismissed-failures";
import { JobProgress } from "./job-card";
import { jobAssetId, jobLabel, jobLink } from "./job-notices";
import { jobView } from "./job-view";
import { againLink, handOver } from "./sent-work";
import { focusPageHeading, UnfinishedCard } from "./unfinished-work";
import { useSentWork } from "./use-sent-work";
import { useWatchedJob } from "./use-watched-job";

const STATE_WORDS = {
  done: "is ready",
  failed: "didn’t finish",
  canceled: "was canceled",
  waiting: "is waiting",
  making: "is being made",
} as const;

/** One job, opened: what was asked for, how it is doing, and Cancel while it is not finished. */
export function JobResult({ jobId }: { jobId: string }) {
  const viewer = useViewer();
  const { job, known, ended, gone, unreachable, temporaryReason, refetch } = useWatchedJob({
    job_id: jobId, intent: "", status: "queued", created_at: 0, updated_at: 0, assets: [],
  }, undefined, false);
  const { hidden, problem, dismiss } = useDismissFailures(viewer.id ?? "");
  const view = jobView(job);
  const label = jobLabel(job, viewer.id);
  const noun = label === "3D model" ? label : label.toLowerCase();
  const heading = `${label} ${view.stopping ? "is stopping" : STATE_WORDS[view.state]}`;
  const lost = !known && (gone || unreachable);
  const status = lost
    ? gone ? "This is not here any more. If it finished, it is in your Library." : "Couldn’t load this job."
    : known
      ? [heading, view.state === "failed" ? view.reason : null].filter(Boolean).join(". ")
      : "Checking your job…";
  const { sent, loading } = useSentWork(known ? viewer.id : null, job);
  if (hidden.includes(jobId)) return null;
  const sentLink = job.history_id ? (
    <Link prefetch={false} className="text-link text-meta inline-flex min-h-11 items-center underline" href={historyRecordHref(job.history_id)}>
      See what you sent
    </Link>
  ) : null;
  return (
    <>
      {/* One region for the whole life of the job, without the time, so a screen reader hears each change once. */}
      <p role="status" aria-live="polite" aria-atomic="true" className={known ? "sr-only" : "text-meta mb-4"}>
        {status}
      </p>
      {lost && !gone ? (
        <button className="text-link min-h-11 min-w-11 px-3 underline" onClick={() => void refetch()}>
          Try again
        </button>
      ) : null}
      {known ? (
        <section className="border-border mb-6 border-b pb-4" aria-label="Job result">
          {view.state === "failed" ? (
            <>
              <UnfinishedCard
                job={job}
                personId={viewer.id ?? ""}
                onDismiss={() => {
                  focusPageHeading();
                  void dismiss([jobId]);
                }}
              />
              {problem ? <p role="alert" className="text-danger text-meta mt-1">{problem}</p> : null}
            </>
          ) : (
            <>
              <h2 className="text-lg font-semibold">{ended ? heading : `Your ${noun}`}</h2>
              {sent?.prompt ? <p className="text-meta mt-1 max-w-prose break-words whitespace-pre-line">“{sent.prompt}”</p> : null}
              {sent?.forgotten ? <p className="text-muted-foreground text-meta mt-1">You chose not to keep the words.</p> : null}
              {ended ? null : (
                <div className="mt-3 max-w-prose space-y-3">
                  <JobProgress view={view} noun={noun} unreachable={unreachable} temporaryReason={temporaryReason} />
                  <div className="flex flex-wrap items-center gap-3">
                    {view.stopping ? null : <CancelWork jobId={jobId} noun={noun} onAsked={() => void refetch()} />}
                    <p className="text-muted-foreground text-meta">
                      Asked for <RelativeTime ts={job.created_at} fallback="" />
                    </p>
                  </div>
                </div>
              )}
              <div className="mt-2 flex flex-wrap items-center gap-x-4">
                {view.state === "done" && jobAssetId(job) ? (
                  <Link prefetch={false} className="text-link inline-flex min-h-11 min-w-11 items-center underline" href={jobLink(job)}>
                    Open result
                  </Link>
                ) : null}
                {view.state === "canceled" && loading ? (
                  <Button variant="outline" size="sm" disabled>Make it again</Button>
                ) : view.state === "canceled" ? (
                  <Button asChild variant="outline" size="sm">
                    <Link prefetch={false} href={againLink(sent, job.intent)} onClick={() => handOver(sent, job.intent, true)}>
                      Make it again
                    </Link>
                  </Button>
                ) : null}
                {sentLink}
              </div>
            </>
          )}
          {view.state === "failed" ? sentLink : null}
        </section>
      ) : null}
    </>
  );
}

export function CancelWork({ jobId, noun, onAsked }: { jobId: string; noun: string; onAsked: () => void }) {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  return (
    <>
      <Button variant="outline" size="sm" onClick={() => { setProblem(null); setOpen(true); }}>
        Cancel
      </Button>
      <ConfirmDialog
        open={open}
        onOpenChange={setOpen}
        title={`Cancel this ${noun}?`}
        description={
          <>
            What is made so far is thrown away. You can’t undo this.
            {problem ? <span role="alert" className="text-danger mt-2 block">{problem}</span> : null}
          </>
        }
        confirmLabel={`Cancel the ${noun}`}
        cancelLabel="Keep making it"
        onConfirm={async () => {
          setProblem(null);
          try {
            await cancelJob(jobId);
          } catch (error) {
            setProblem(sentenceForPeople((error as Error).message) ?? "Couldn’t cancel this. Try again.");
            throw error;
          }
          onAsked();
          // Its tile on Home and in the Library says that it is stopping now, not at the next look.
          void queryClient.invalidateQueries({ queryKey: ["person-jobs"] });
        }}
      />
    </>
  );
}
