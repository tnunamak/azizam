"use client";

import { useRef, useState, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Blocks } from "lucide-react";
import { CancelWork } from "@/components/jobs/job-result";
import { KEEPS_GOING } from "@/components/jobs/job-view";
import { workNoun } from "@/components/jobs/sent-work";
import { useFileJob } from "@/components/jobs/use-file-job";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import { Spinner } from "@/components/ui/spinner";
import {
  jobAction,
  jobChoice,
  jobModelName,
  jobRunning,
  offersForFile,
  runKey,
  runOnLibraryItem,
  type JobOffer,
} from "@/lib/file-jobs";
import { productApi } from "@/lib/product-api";

/**
 * What can be made from one Library item: the action buttons (after `children`, the item's other actions), how a
 * started job is doing, and what it made. Shown only for jobs the gateway offers this person and that take this file.
 */
export function ItemJobs({ assetId, mediaType, personId, enabled, children, made }: {
  assetId: string;
  mediaType: string;
  personId: string;
  /** The person made or uploaded this item and its file is stored. */
  enabled: boolean;
  children: ReactNode;
  /** The items already made from this one, drawn by the Library. */
  made: ReactNode;
}) {
  const { data: offered } = useQuery({
    queryKey: ["models", "catalog", "try-jobs"],
    queryFn: productApi.tryJobs,
    enabled,
    staleTime: 60_000,
    retry: false,
  });
  const offers = enabled ? offersForFile(offered, mediaType) : [];
  const [asking, setAsking] = useState<JobOffer | null>(null);
  const { started, job, running, follow } = useFileJob(personId, assetId);
  const queryClient = useQueryClient();
  const stopping = job?.cancel_requested === true;
  const startedOffer = offers.find((offer) => offer.id === started?.offerId);
  const failed = job?.status === "failed" ? job.error?.trim() || "This couldn’t finish. Try again." : null;
  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        {children}
        {running ? null : offers.map((offer) => (
          <Button key={offer.id} type="button" variant="outline" size="sm" onClick={() => setAsking(offer)}>
            <Blocks aria-hidden="true" />
            {jobAction(offer)}
          </Button>
        ))}
      </div>
      {running ? (
        <div role="status" className="bg-muted rounded-control flex items-start gap-3 p-3">
          <Spinner className="mt-0.5 size-4 shrink-0" />
          <div className="min-w-0">
            <p className="text-meta font-medium">{stopping ? "Stopping…" : startedOffer ? jobRunning(startedOffer) : "Working on it…"}</p>
            <p className="text-muted-foreground text-meta">{KEEPS_GOING}</p>
          </div>
        </div>
      ) : null}
      {running && job && !stopping ? (
        <CancelWork
          jobId={job.job_id}
          noun={workNoun(personId, job)}
          onAsked={() => void queryClient.invalidateQueries({ queryKey: ["person-job", personId, job.job_id] })}
        />
      ) : null}
      {failed ? <p role="alert" className="text-destructive text-meta">{failed}</p> : null}
      {made}
      <Dialog open={asking !== null} onOpenChange={(open) => !open && setAsking(null)}>
        {asking ? (
          <StartJob
            offer={asking}
            onCancel={() => setAsking(null)}
            onStart={async (model) => {
              const jobId = await runOnLibraryItem(await runKey(personId), asking, model, assetId);
              follow({ jobId, offerId: asking.id });
              setAsking(null);
            }}
          />
        ) : null}
      </Dialog>
    </>
  );
}

function StartJob({ offer, onCancel, onStart }: {
  offer: JobOffer;
  onCancel: () => void;
  onStart: (model: string) => Promise<void>;
}) {
  const [model, setModel] = useState(offer.models[0].id);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const first = useRef<HTMLButtonElement>(null);
  const blockWhilePending = (event: Event) => {
    if (pending) event.preventDefault();
  };
  async function start() {
    setPending(true);
    setError(null);
    try {
      await onStart(model);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Couldn’t start this. Try again.");
      setPending(false);
    }
  }
  return (
    <DialogContent
      showCloseButton={false}
      className="gap-0! sm:max-w-md"
      onOpenAutoFocus={(event) => {
        event.preventDefault();
        first.current?.focus();
      }}
      onEscapeKeyDown={blockWhilePending}
      onInteractOutside={blockWhilePending}
    >
      <DialogHeader className="gap-1.5 text-left">
        <DialogTitle>{jobAction(offer)}</DialogTitle>
        {offer.words.help ? <DialogDescription>{offer.words.help}</DialogDescription> : null}
      </DialogHeader>
      {offer.models.length > 1 ? (
        <RadioGroup value={model} onValueChange={setModel} disabled={pending} aria-label={jobChoice(offer)} className="mt-4 gap-0!">
          {offer.models.map((item) => (
            <label key={item.id} className="flex min-h-11 items-center gap-3">
              <RadioGroupItem ref={item.id === offer.models[0].id ? first : undefined} value={item.id} />
              {jobModelName(item)}
            </label>
          ))}
        </RadioGroup>
      ) : null}
      {error ? <p role="alert" className="text-destructive mt-4 text-sm">{error}</p> : null}
      <DialogFooter className="mt-6">
        <Button type="button" size="md" variant="ghost" disabled={pending} onClick={onCancel}>Cancel</Button>
        <Button
          ref={offer.models.length > 1 ? undefined : first}
          type="button"
          size="md"
          disabled={pending}
          aria-busy={pending || undefined}
          onClick={() => void start()}
        >
          {pending ? <Spinner className="size-4" /> : null}
          {jobAction(offer)}
        </Button>
      </DialogFooter>
    </DialogContent>
  );
}
