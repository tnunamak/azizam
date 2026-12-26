"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useEffect, useState } from "react";
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { History } from "lucide-react";
import { toast } from "@/lib/toast";
import { accountApi } from "@/lib/account-api";
import { EmptyState } from "@/components/product/empty-state";
import { ErrorState } from "@/components/product/error-state";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { useModelName } from "@/lib/use-model-name";
import {
  periodWords,
  requestHistoryKey,
  requestHistoryListKey,
  requestHeading,
  requestKind,
  requestSubtitle,
  statusWords,
  type RequestHistoryItem,
} from "@/lib/request-history";
import { HistoryDetail } from "./history-detail";
import { RequestTime } from "./request-time";

const rowClass =
  "flex min-h-11 w-full min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1 sm:gap-x-4 px-4 py-3 text-left hover:bg-muted/50 focus-visible:bg-muted/50";

/** The person's kept requests, newest first, with the one-request and delete-all actions. */
export function HistoryList() {
  const queryClient = useQueryClient();
  const nameModel = useModelName();
  const linkedId = useSearchParams()?.get("request") ?? null;
  const [openId, setOpenId] = useState<string | null>(null);
  // A job links to its own request here.
  useEffect(() => setOpenId(linkedId), [linkedId]);
  const [confirm, setConfirm] = useState<"all" | { one: string } | null>(null);
  const { data: choice } = useQuery({
    queryKey: requestHistoryKey,
    queryFn: accountApi.requestHistory,
  });
  const {
    data: listPages,
    error: listError,
    fetchNextPage,
    hasNextPage,
    isError: listFailed,
    isFetchingNextPage,
    isPending: listPending,
    isRefetching: listRefetching,
    refetch: retryList,
  } = useInfiniteQuery({
    queryKey: requestHistoryListKey,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam }) => accountApi.requestHistoryPage(pageParam),
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    retry: false,
  });
  const refreshList = () =>
    queryClient.invalidateQueries({ queryKey: requestHistoryListKey });
  const removeOne = useMutation({
    mutationFn: (recordId: string) =>
      accountApi.deleteRequestHistoryRecord(recordId),
    onSuccess: () => {
      setOpenId(null);
      toast.success("Deleted this request.");
      void refreshList();
    },
    onError: (failure) => {
      toast.error(
        failure instanceof Error && failure.message
          ? failure.message
          : "This request wasn’t deleted. Try again.",
      );
      void refreshList();
    },
  });
  const removeAll = useMutation({
    mutationFn: accountApi.deleteAllRequestHistory,
    onSuccess: (result) => {
      setOpenId(null);
      toast.success(
        result.pending
          ? "Deletion pending. Azizam will keep retrying."
          : "Deleted all request history.",
      );
      void refreshList();
    },
    onError: (failure) => {
      toast.error(
        failure instanceof Error && failure.message
          ? failure.message
          : "Your history wasn’t deleted. Try again.",
      );
      void refreshList();
    },
  });

  if (listPending)
    return (
      <div role="status" aria-label="Loading your history" aria-busy="true">
        <Skeleton className="h-16 w-full" />
        <Skeleton className="mt-2 h-16 w-full" />
      </div>
    );
  if (listFailed)
    return (
      <ErrorState
        heading="Couldn’t load your history"
        error={listError}
        onRetry={() => void retryList()}
        retrying={listRefetching}
      />
    );

  const seen = new Set<string>();
  const rows: RequestHistoryItem[] =
    listPages?.pages.flatMap((page) => page.requests).filter((item) => {
      if (seen.has(item.record_id)) return false;
      seen.add(item.record_id);
      return true;
    }) ?? [];
  // The owner's switch comes first: when it is off for everyone, the member's own choice changes nothing.
  const householdOff = choice?.household_off === true;
  const keeps = !householdOff && (choice?.keep ?? true);
  // The period is the gateway's; until the choice has loaded, the screen says nothing about it.
  const period = choice ? periodWords(choice.retention) : null;

  if (rows.length === 0)
    return (
      <EmptyState
        icon={History}
        title={householdOff ? "History is off on this gateway" : keeps ? "No requests yet" : "History is off"}
        description={
          householdOff
            ? "The owner has turned request history off for everyone, so nothing new is kept."
            : keeps
              ? `Requests your apps send are kept here${period ? ` for ${period}` : ""}. Try a request to see one.`
              : "Azizam doesn’t keep new requests. Turn it on in Your settings to keep them here."
        }
        action={
          householdOff ? undefined : keeps ? (
            <Button asChild size="sm">
              <Link prefetch={false} href="/try">
                Open Try
              </Link>
            </Button>
          ) : (
            <Button asChild size="sm">
              <Link prefetch={false} href="/account#history">
                Open Your settings
              </Link>
            </Button>
          )
        }
      />
    );

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-muted-foreground text-meta">
          {householdOff
            ? "History is off on this gateway. Nothing new is kept."
            : keeps
              ? period
                ? `Kept for ${period}.`
                : "Kept for as long as your settings allow."
              : "History is off. Nothing new is kept."}
        </p>
        <Button
          variant="outline"
          size="sm"
          disabled={removeAll.isPending}
          onClick={() => setConfirm("all")}
        >
          Delete all history
        </Button>
      </div>
      <ul aria-label="Kept requests" className="divide-border divide-y rounded-lg border">
        {rows.map((item) => {
          const kind = requestKind(item.summary.route);
          const title = requestHeading(item.summary, nameModel);
          // The name leads. Under it: the capability's label when the gateway wrote one, then what was asked. A run
          // with neither has the kind's word stand in when its name is more specific than the kind.
          const named = title !== kind.label;
          const asked =
            requestSubtitle(item.summary, title) ?? (named && kind.shape !== "other" ? kind.label : null);
          const source = item.app_name ?? "Browser";
          return (
            <li key={item.record_id}>
              <button
                type="button"
                className={rowClass}
                onClick={() => setOpenId(item.record_id)}
              >
                {/* One element for each fact; the order and widths change by screen. On a phone the name has its own
                    full-width line, with the source and the time under it. */}
                <RequestTime
                  at={item.created_at}
                  className="text-muted-foreground text-meta order-3 sm:order-1 sm:w-36 sm:shrink-0"
                />
                <span className="order-1 min-w-0 basis-full sm:order-2 sm:flex-1 sm:basis-0">
                  <span className="block truncate font-medium">{title}</span>
                  {asked ? (
                    <span className="text-muted-foreground text-meta block truncate">
                      {asked}
                    </span>
                  ) : null}
                </span>
                <span className="text-muted-foreground text-meta order-2 max-w-40 truncate after:ml-1.5 after:content-['·'] sm:order-3 sm:w-24 sm:max-w-none sm:after:content-none">
                  {source}
                </span>
                <span className="text-meta order-4 ml-auto sm:w-24 sm:text-right">
                  {statusWords(item.summary.status)}
                </span>
              </button>
            </li>
          );
        })}
      </ul>
      {hasNextPage ? (
        <div className="flex justify-center">
          <Button
            variant="outline"
            disabled={isFetchingNextPage}
            onClick={() => void fetchNextPage()}
          >
            {isFetchingNextPage ? "Loading more…" : "Load more"}
          </Button>
        </div>
      ) : null}
      <HistoryDetail
        recordId={openId}
        app={rows.find((row) => row.record_id === openId)?.app_name ?? null}
        onOpenChange={(open) => !open && setOpenId(null)}
        onRequestDelete={(recordId) => setConfirm({ one: recordId })}
      />
      <ConfirmDialog
        open={confirm !== null}
        onOpenChange={(open) => !open && setConfirm(null)}
        title={
          confirm === "all"
            ? "Delete all request history?"
            : "Delete this request?"
        }
        description={
          confirm === "all"
            ? "Azizam deletes every request and reply it kept for you. Pictures, audio and video in Library stay. This can’t be undone."
            : "Azizam deletes what it kept for this request: what was sent and what came back. Receipts and Library items stay."
        }
        confirmLabel={confirm === "all" ? "Delete all" : "Delete request"}
        onConfirm={async () => {
          if (confirm === "all") await removeAll.mutateAsync();
          else if (confirm) await removeOne.mutateAsync(confirm.one);
        }}
      />
    </div>
  );
}
