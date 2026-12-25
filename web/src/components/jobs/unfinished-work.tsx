"use client";

import Link from "next/link";
import { useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { CircleAlert } from "lucide-react";
import { RelativeTime } from "@/components/product/relative-time";
import { useViewer } from "@/components/shell/session";
import { Button } from "@/components/ui/button";
import { unfinishedKey, useDismissFailures } from "./dismissed-failures";
import { jobRequest, type LongJob } from "./job-notices";
import { jobView } from "./job-view";
import { againLink, filesAreGone, handOver, workNoun } from "./sent-work";
import { useSentWork } from "./use-sent-work";

const SHOWN = 3;
/** A failure older than a week is old news: it stays in the history and is not brought up again. */
const RECENT_S = 7 * 86_400;

/**
 * What a person asked for and did not get, on Home and in the Library, until they dismiss it or try it again. The
 * notice in the corner goes after seconds, so a person who was away would never learn of it.
 */
export function UnfinishedWork({ except, className }: { /** Shown elsewhere on this page. */ except?: string | null; className?: string }) {
  const viewer = useViewer();
  return viewer.authenticated && viewer.id ? (
    <Failures key={viewer.id} personId={viewer.id} except={except} className={className} />
  ) : null;
}

function Failures({ personId, except, className }: { personId: string; except?: string | null; className?: string }) {
  const section = useRef<HTMLElement>(null);
  const [since] = useState(() => Math.floor(Date.now() / 1000) - RECENT_S);
  const { hidden, problem, dismiss } = useDismissFailures(personId);
  const { data } = useQuery({
    queryKey: unfinishedKey(personId),
    queryFn: ({ signal }) => jobRequest<{ jobs: LongJob[] }>("/me/api/jobs", signal),
    staleTime: 30_000,
    retry: false,
  });
  const failures = (data?.jobs ?? []).filter(
    (job) =>
      jobView(job).state === "failed" &&
      job.job_id !== except &&
      job.updated_at >= since &&
      !job.dismissed &&
      !hidden.includes(job.job_id),
  );
  if (!failures.length) return null;
  const putAway = (ids: string[]) => {
    focusAfter(section.current, ids);
    void dismiss(ids);
  };
  return (
    <section ref={section} aria-label="Not finished" className={className}>
      <ul className="space-y-2">
        {failures.slice(0, SHOWN).map((job) => (
          <li key={job.job_id} data-failed-job={job.job_id}>
            <UnfinishedCard
              job={job}
              personId={personId}
              onDismiss={() => putAway([job.job_id])}
              onSentAgain={() => void dismiss([job.job_id])}
            />
          </li>
        ))}
      </ul>
      {failures.length > 1 ? (
        <Button variant="ghost" size="sm" className="mt-1" onClick={() => putAway(failures.map((job) => job.job_id))}>
          Dismiss all {failures.length}
        </Button>
      ) : null}
      {problem ? <p role="alert" className="text-danger text-meta mt-1">{problem}</p> : null}
    </section>
  );
}

/** The button a person pressed goes away: the next card's takes the focus, else the page's heading. */
function focusAfter(section: HTMLElement | null, ids: string[]) {
  const cards = Array.from(section?.querySelectorAll<HTMLElement>("[data-failed-job]") ?? []);
  const next = cards.find((card) => !ids.includes(card.dataset.failedJob ?? ""))?.querySelector<HTMLElement>("[data-dismiss]");
  if (next) next.focus();
  else focusPageHeading();
}

export function focusPageHeading() {
  const heading = document.querySelector<HTMLElement>("main h1, h1");
  if (!heading) return;
  if (!heading.hasAttribute("tabindex")) heading.tabIndex = -1;
  heading.focus({ preventScroll: true });
}

export function UnfinishedCard({
  job,
  personId,
  onDismiss,
  onSentAgain,
}: {
  job: LongJob;
  personId: string;
  onDismiss: () => void;
  /** The same request is on its way again, so this failure is dealt with. */
  onSentAgain: () => void;
}) {
  const noun = workNoun(personId, job);
  const { reason, sameCanWork } = jobView(job);
  const { sent, loading } = useSentWork(personId, job);
  const edit = !sameCanWork && reason !== null;
  const lostFiles = sent !== null && !sent.forgotten && filesAreGone(sent);
  return (
    <div className="bg-card rounded-control flex flex-wrap items-start gap-3 border p-3">
      <CircleAlert aria-hidden="true" className="text-danger mt-0.5 size-4 shrink-0" />
      <div className="min-w-0 flex-1 basis-56">
        <p className="text-meta break-words">
          <span className="font-medium">Your {noun} didn’t finish:</span>{" "}
          {reason ?? "Something went wrong and we don’t know what."}
        </p>
        {sent?.prompt ? <p className="text-muted-foreground text-meta mt-0.5 line-clamp-2 break-words">“{sent.prompt}”</p> : null}
        {sent?.forgotten ? (
          <p className="text-muted-foreground text-meta mt-0.5">You chose not to keep the words, so you need to write them again.</p>
        ) : null}
        {lostFiles ? (
          <p className="text-muted-foreground text-meta mt-0.5">
            Your {sent.pictures ? "photo" : "file"} is not kept here. Choose it again in Try.
          </p>
        ) : null}
        <p className="text-muted-foreground text-badge mt-0.5">
          <RelativeTime ts={job.updated_at} fallback="" />
        </p>
      </div>
      <div className="flex flex-wrap gap-2">
        {loading ? (
          // The words are on their way: the link would open Try without them.
          <Button variant="outline" size="sm" disabled>
            {edit ? "Edit and run again" : "Try again"}
          </Button>
        ) : (
          <Button asChild variant="outline" size="sm">
            <Link
              prefetch={false}
              href={againLink(sent, job.intent)}
              // Sent again: this failure is dealt with. Try shows how the new one goes.
              onClick={() => {
                if (handOver(sent, edit)) onSentAgain();
              }}
            >
              {edit ? "Edit and run again" : "Try again"}
            </Link>
          </Button>
        )}
        <Button variant="ghost" size="sm" data-dismiss aria-label={`Dismiss: your ${noun} didn’t finish`} onClick={onDismiss}>
          Dismiss
        </Button>
      </div>
    </div>
  );
}
