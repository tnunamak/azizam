"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { accountApi } from "@/lib/account-api";
import { ErrorState } from "@/components/product/error-state";
import { TechnicalDetails } from "@/components/product/technical-details";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { useModelName } from "@/lib/use-model-name";
import { contentOf, hasRemovedDetails } from "@/lib/request-content";
import {
  keptSentence,
  requestHeading,
  requestHistoryListKey,
  routeWords,
  sizeWords,
  statusWords,
  type RequestHistoryRecord,
} from "@/lib/request-history";
import { RequestBody } from "./history-kinds";
import { RequestTime } from "./request-time";

/**
 * One kept request, as its kind reads it: the model's name and when it was made at the top, what was sent and what came
 * back in the middle, and the raw record folded away at the bottom.
 */
export function HistoryDetail({
  recordId,
  app,
  onOpenChange,
  onRequestDelete,
}: {
  recordId: string | null;
  /** The app the request came through, from its list row; null when it came from the browser. */
  app: string | null;
  onOpenChange: (open: boolean) => void;
  onRequestDelete: (recordId: string) => void;
}) {
  const nameModel = useModelName();
  const {
    data,
    error: recordError,
    isError: recordFailed,
    isPending: recordPending,
    isRefetching: recordRefetching,
    refetch: retryRecord,
  } = useQuery({
    queryKey: ["account", "request-history", "record", recordId],
    queryFn: () => accountApi.requestHistoryRecord(recordId ?? ""),
    enabled: recordId !== null,
    retry: false,
    // A panel left open past the end of a recording's time stops offering it.
    refetchInterval: ({ state }) => rereadAfterMs(state.data?.recording?.kept_until, Date.now()),
  });
  const requestId = data?.request_id ?? null;
  const { data: receiptData, isPending: receiptIsPending } = useQuery({
    queryKey: ["account", "request-history", "receipt", requestId],
    queryFn: () => accountApi.receiptRetention(requestId ?? ""),
    enabled: requestId !== null,
    retry: false,
    // History is committed before its receipt entry. Re-read that brief empty/error window,
    // but never poll a terminal decision or turn a missing receipt into an unbounded loop.
    refetchInterval: (query) =>
      query.state.data?.retention?.some((entry) => entry.kind === "request_history") ||
      query.state.dataUpdateCount + query.state.errorUpdateCount >= 15
        ? false
        : 500,
  });
  const sentence = keptSentence(
    receiptData?.retention?.find((entry) => entry.kind === "request_history"),
  );

  return (
    <Sheet open={recordId !== null} onOpenChange={onOpenChange}>
      {/* The sheet's base classes (w-3/4, sm:max-w-sm) do not merge with these: cn only joins, so the ! forms win. */}
      <SheetContent className="!w-full min-w-0 overflow-x-hidden overflow-y-auto sm:!max-w-lg">
        <SheetHeader className="pr-14">
          <SheetTitle className="break-words">
            {data ? requestHeading(data.summary, nameModel) : "Request"}
          </SheetTitle>
          <SheetDescription>
            {data ? <RequestTime at={data.created_at} /> : "Kept request"}
          </SheetDescription>
        </SheetHeader>
        {recordPending ? (
          <div role="status" aria-label="Loading this request" aria-busy="true">
            <Skeleton className="h-24 w-full" />
          </div>
        ) : recordFailed ? (
          <ErrorState
            heading="Couldn’t load this request"
            error={recordError}
            onRetry={() => void retryRecord()}
            retrying={recordRefetching}
          />
        ) : data ? (
          <Details
            record={data}
            app={app}
            sentence={sentence}
            receiptPending={requestId !== null && receiptIsPending}
            onRequestDelete={() => onRequestDelete(data.record_id)}
          />
        ) : null}
      </SheetContent>
    </Sheet>
  );
}

function Details({
  record,
  app,
  sentence,
  receiptPending,
  onRequestDelete,
}: {
  record: RequestHistoryRecord;
  app: string | null;
  sentence: string | null;
  receiptPending: boolean;
  onRequestDelete: () => void;
}) {
  return (
    <div className="min-w-0 space-y-5 px-4 pb-6">
      <RequestBody
        content={contentOf(record)}
        requestId={record.request_id}
        assetId={record.summary.run?.asset_id ?? null}
      />
      <KeptRecording record={record} />
      <div className="text-muted-foreground text-meta space-y-1">
        {hasRemovedDetails(record) ? (
          <p>Some details weren’t kept (keys and links are never saved).</p>
        ) : null}
        {record.omissions.length > 0 ? (
          <p>Part of this wasn’t kept, because it was too large or couldn’t be read.</p>
        ) : null}
        <p>
          {sentence ??
            (receiptPending
              ? "Checking the receipt…"
              : "The receipt for this request isn’t available.")}
        </p>
      </div>
      <div>
        <Button variant="outline" onClick={onRequestDelete}>
          Delete this request
        </Button>
      </div>
      <TechnicalDetails text={technicalWords(record, app)} />
    </div>
  );
}

/** When to read a record again: just after its recording's time ends, or never when it has none. */
export function rereadAfterMs(keptUntil: number | undefined, nowMs: number): number | false {
  if (!keptUntil) return false;
  const left = keptUntil * 1000 - nowMs;
  // This clock may run ahead of the gateway's: then ask again now and then, not every second.
  return left > 0 ? left + 1000 : 30_000;
}

/** The recording of a transcription that failed: run it again, or save it, while it is kept. */
function KeptRecording({ record }: { record: RequestHistoryRecord }) {
  const queryClient = useQueryClient();
  const again = useMutation({
    mutationFn: () => accountApi.runRecordingAgain(record.record_id),
    // After a failure too: the recording may have ended or been deleted meanwhile, and the record says so.
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: requestHistoryListKey });
      void queryClient.invalidateQueries({ queryKey: ["account", "request-history", "record", record.record_id] });
    },
  });
  if (again.isSuccess)
    return (
      <section aria-labelledby="history-new-transcript" role="status" className="space-y-2">
        <h3 id="history-new-transcript" className="text-sm font-medium">
          New transcript
        </h3>
        {again.data?.text ? (
          <p className="text-sm break-words whitespace-pre-wrap">{again.data.text}</p>
        ) : null}
        <p className="text-muted-foreground text-meta">
          This run is a request of its own, at the top of History. The recording is no longer kept.
        </p>
      </section>
    );
  const recording = record.recording;
  const failure = again.isError ? (
    <p role="alert" className="text-destructive text-sm">
      {again.error instanceof Error && again.error.message ? again.error.message : "It failed again."}{" "}
      {recording ? "The recording is still kept." : "The recording is no longer kept."}
    </p>
  ) : null;
  if (!recording) return failure;
  const until = new Date(recording.kept_until * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  return (
    <section aria-labelledby="history-recording" className="space-y-3">
      <div className="space-y-1">
        <h3 id="history-recording" className="text-sm font-medium">
          Your recording is safe
        </h3>
        <p className="text-muted-foreground text-meta">
          This transcription failed, so Azizam kept the recording ({sizeWords(recording.bytes)}) until {until}.
        </p>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button onClick={() => again.mutate()} disabled={again.isPending}>
          {again.isPending ? "Transcribing…" : "Run again"}
        </Button>
        <Button variant="outline" asChild>
          <a href={accountApi.recordingUrl(record.record_id)} download={recording.filename}>
            Download recording
          </a>
        </Button>
      </div>
      {failure}
    </section>
  );
}

/** The app, route and status, then the record as it was kept, headers included. Only Technical details shows them. */
export function technicalWords(record: RequestHistoryRecord, app: string | null): string {
  const sections = [
    `App: ${app ?? "Browser"}`,
    `Route: ${routeWords(record.summary.route) || "—"}`,
    `Status: ${statusWords(record.summary.status)}`,
    `Sent:\n${JSON.stringify(record.parts.accepted ?? null, null, 2)}`,
  ];
  if (record.parts.received !== undefined)
    sections.push(`Came back:\n${JSON.stringify(record.parts.received, null, 2)}`);
  return sections.join("\n\n");
}
