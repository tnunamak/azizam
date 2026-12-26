"use client";

import { lazy, Suspense } from "react";
import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { RefreshCcw } from "lucide-react";
import { useViewer } from "@/components/shell/session";
import { Button } from "@/components/ui/button";
import { RelativeTime } from "@/components/ui/relative-time";
import { Skeleton } from "@/components/ui/skeleton";
import { ErrorState, EmptyState } from "@/components/product";
import { capabilityMeta, SectionHeading } from "@/components/product/readiness";
import {
  Callout,
  CapabilityList,
  StateWord,
  StatusLine,
} from "@/components/product/status-ui";
import { CapNotice } from "@/components/product/cap-notice";
import { PageHeader } from "@/components/product/page-header";
import { WhatsNew } from "@/components/product/whats-new";
import { api, ApiError, queryKeys } from "@/lib/api";
import { OUTAGE_MESSAGE, outageCount } from "@/lib/error-copy";
import { REAUTH_REQUIRED_CODE } from "@/lib/reauth";
import { productApi, type MemberStatusCapability } from "@/lib/product-api";
import {
  activeCapRefusal,
  CAP_WARNING,
  capabilityView,
  verdictFor,
  isInFlight,
  isSuccess,
  isTerminalFailure,
} from "@/lib/capability-state";
import {
  capabilityLabel,
  capabilityKeyForRequest,
  useCapabilityViews,
} from "@/lib/use-capability-views";
import { askOwner, useOwnerName } from "@/lib/use-owner-name";
import { appPlumbingCapabilities, memberTerms } from "@/lib/terms";

// The owner's operational view is a large module that members never render.
const StatusClient = lazy(() =>
  import("./status-client").then((module) => ({ default: module.StatusClient })),
);

function usableNames(capability: MemberStatusCapability): string[] {
  return Array.from(
    new Set(
      [...(capability.use_names ?? []), capability.use_name].filter(
        (name): name is string => Boolean(name),
      ),
    ),
  );
}

/** Receipt states use the same words everywhere: Failed, Refused, In progress. */
function receiptWord(status: string | null) {
  if (isTerminalFailure(status))
    return { word: "Failed", tone: "bad" as const };
  if (String(status ?? "").toLowerCase() === "rejected")
    return { word: "Refused", tone: "warn" as const };
  if (isInFlight(status)) return { word: "In progress", tone: "busy" as const };
  if (isSuccess(status)) return null;
  return { word: "Outcome not recorded", tone: "unknown" as const };
}

export function MemberStatus({ requestsOnly = false }: { requestsOnly?: boolean } = {}) {
  const ownerName = useOwnerName();
  const { data, error, isPending, isError, isFetching, refetch } = useQuery({
    queryKey: ["account", "status"],
    queryFn: productApi.status,
    retry: (count, cause) =>
      !(cause instanceof ApiError && cause.status < 500) && count < 2,
    refetchInterval: 30_000,
  });
  const retryStatus = () => void refetch();
  const model = useCapabilityViews(false);
  // One outage, one error: the status read and the model read failing together
  // say so once, and one "Try again" asks both again.
  const outage = !requestsOnly && outageCount([isError ? error : null, model.isError ? model.error : null]) >= 2;
  const refreshAll = () => {
    retryStatus();
    if (outage) model.refetch();
  };
  // On the owner's page this view only adds "your requests"; the owner view
  // reads the gateway status itself and has already said so if that failed.
  const ownerStatus = useQuery({ queryKey: queryKeys.status, queryFn: api.status, enabled: false });
  const ownerStatusFailed = ownerStatus.isError;
  const expired =
    error instanceof ApiError &&
    error.status === 401 &&
    error.code !== REAUTH_REQUIRED_CODE;
  const refusal = activeCapRefusal(model.requests);
  // Home and Status read the same snapshot. If Home has no rows (an older
  // gateway), the Status rows go through the same model instead.
  const memberRows = (data?.capabilities ?? []).filter(
    (row) => !appPlumbingCapabilities.has(row.capability),
  );
  const capabilityViews = model.views.length
    ? model.views
    : memberRows.map((row) =>
        capabilityView(
          {
            key: row.capability,
            label: capabilityLabel(
              row.capability,
              row.capability_title,
            ),
            status: row.status,
            reason_code: row.reason_code,
            available: row.available,
            evidence:
              typeof row.observed_at_s === "number"
                ? { source: "status", observed_at_s: row.observed_at_s }
                : null,
            message: row.availability?.message ?? null,
            resumesAt: row.availability?.resumes_at ?? null,
          },
          { now: Date.now() / 1000, requests: model.requests },
        ),
      );
  const modelVerdict = model.views.length
    ? model.verdict
    : verdictFor(capabilityViews);
  const views = new Map(capabilityViews.map((view) => [view.key, view]));

  // A failure still matters only while no later request for the same
  // capability has succeeded.
  const receipts = data?.receipts ?? [];
  const unresolved = receipts.find((receipt) => {
    if (!isTerminalFailure(receipt.status)) return false;
    const capability = capabilityKeyForRequest(receipt.intent, undefined, data?.capabilities ?? []);
    return !receipts.some(
      (other) =>
        capabilityKeyForRequest(other.intent, undefined, data?.capabilities ?? []) === capability &&
        isSuccess(other.status) &&
        (other.created_at ?? 0) > (receipt.created_at ?? 0),
    );
  });
  const unresolvedView = unresolved
    ? views.get(capabilityKeyForRequest(unresolved.intent, undefined, data?.capabilities ?? []) ?? "")
    : undefined;

  // A failed refresh never keeps an old verdict on screen.
  const verdict =
    isPending || model.isPending
      ? { tone: "unknown" as const, text: "Checking" }
      : isError || model.isError || data == null
        ? { tone: "unknown" as const, text: "Couldn’t check status" }
        : modelVerdict;
  // No check time while checking or after a failed check (red team round 2).
  const checkedAt =
    isPending || model.isPending || isError || model.isError
      ? null
      : modelVerdict.checkedAt;

  return (
    <div className="page-read min-w-0">
      {!requestsOnly ? <PageHeader
        title="Status"
        actions={
          <Button
            variant="outline"
            size="sm"
            disabled={isFetching || model.isFetching}
            onClick={() => {
              void refetch();
              model.refetch();
            }}
          >
            <RefreshCcw aria-hidden="true" />
            <span className="max-sm:sr-only">
              {isFetching ? "Checking…" : "Refresh status"}
            </span>
          </Button>
        }
      >
        <StatusLine
          tone={verdict.tone}
          text={verdict.text}
          checkedAt={checkedAt}
          unconfirmed={
            isPending || model.isPending ? 0 : modelVerdict.unconfirmed
          }
        />
      </PageHeader> : null}
      <div className="flex min-w-0 flex-col gap-(--space-section)">
        {isPending ? (
          <div
            role="status"
            aria-label={requestsOnly ? "Loading your requests" : "Loading your model status"}
            aria-busy="true"
            className="space-y-4"
          >
            <Skeleton className="h-10 w-2/3" />
            <Skeleton className="rounded-panel h-64 w-full" />
          </div>
        ) : expired ? (
          <EmptyState
            title="Sign in to see your status"
            description="Your session has ended. Sign in to view the models available to your account."
            action={
              <Button asChild>
                <Link prefetch={false} href="/sign-in/?return_to=%2Fstatus%2F">
                  Sign in
                </Link>
              </Button>
            }
          />
        ) : isError ? (
          // On the owner's page the owner view above reports the outage once.
          requestsOnly && ownerStatusFailed ? null : (
            <ErrorState
              thing={requestsOnly ? "your requests" : "your status"}
              heading={outage ? "Couldn’t check status" : undefined}
              message={outage ? OUTAGE_MESSAGE : undefined}
              error={error}
              onRetry={refreshAll}
              retrying={isFetching || model.isFetching}
            />
          )
        ) : data ? (
          <div className="grid items-start gap-(--space-section)">
            {!requestsOnly ? <div className="min-w-0 space-y-(--space-section)">
              {refusal ? (
                <CapNotice
                  warning={
                    (refusal.warnings ?? []).find((text) =>
                      CAP_WARNING.test(text),
                    ) ?? ""
                  }
                  at={refusal.at}
                  owner={false}
                />
              ) : null}
              {unresolved ? (
                <Callout
                  severity="attention"
                  title={`Your ${(unresolvedView?.label ?? "latest").toLowerCase()} request failed`}
                  meta={<RelativeTime ts={unresolved.created_at} fallback="" />}
                  actions={
                    <a
                      href={unresolved.href}
                      className="text-link inline-flex min-h-8 max-sm:min-h-11 items-center text-meta font-medium underline-offset-4 hover:underline sm:min-h-0"
                    >
                      Open receipt
                    </a>
                  }
                >
                  <p>
                    Your app reached Azizam.
                    {unresolved.reason ? ` ${unresolved.reason}` : null}
                    {unresolvedView && !(unresolved.reason && unresolvedView.state === "ready")
                      ? ` ${unresolvedView.label} is ${unresolvedView.word.toLowerCase()} now${unresolvedView.detail ? `: ${unresolvedView.detail.charAt(0).toLowerCase()}${unresolvedView.detail.slice(1)}` : "."}`
                      : ""}
                    {unresolvedView?.state === "ready" && !unresolved.reason ? " Try again." : ""}
                  </p>
                </Callout>
              ) : null}
              <section aria-labelledby="capability-status-heading">
                <SectionHeading
                  id="capability-status-heading"
                  title={memberTerms.whatYouCanUse}
                />
                {model.isPending ? <p className="text-muted-foreground text-meta">Checking available models…</p> : model.isError ? (
                  <ErrorState thing="the available models" error={model.error} onRetry={model.refetch} retrying={model.isFetching} />
                ) : capabilityViews.length ? (
                  <CapabilityList views={capabilityViews} columns={2} />
                ) : (
                  <EmptyState
                    title="No models are available to your account yet"
                    description={`${askOwner(ownerName)} to connect a model and give you access.`}
                  />
                )}
                {memberRows.length ? (
                  <details className="mt-4 text-meta">
                    <summary className="text-muted-foreground hover:text-foreground flex min-h-8 max-sm:min-h-11 w-fit cursor-pointer items-center font-medium sm:min-h-8">
                      Model names
                    </summary>
                    <dl className="text-muted-foreground mt-2 space-y-2">
                      {memberRows.map((capability) => (
                        <div key={capability.capability}>
                          <dt className="text-foreground">
                            {capability.capability_title ?? "Capability"}
                            {" · "}
                            <span>
                              {capability.recommended_model ??
                                capability.title ??
                                "Model details unavailable"}
                            </span>
                          </dt>
                          {usableNames(capability).length ? (
                            <dd>
                              <span className="sr-only">
                                Names you can use:{" "}
                              </span>
                              <span className="font-mono text-meta break-all">
                                {usableNames(capability).join(", ")}
                              </span>
                            </dd>
                          ) : null}
                          {capability.summary ? (
                            <dd>{capability.summary}</dd>
                          ) : null}
                        </div>
                      ))}
                    </dl>
                  </details>
                ) : null}
              </section>
            </div> : null}
            <section
              aria-labelledby="recent-status-heading"
              className="min-w-0"
            >
              <SectionHeading
                id="recent-status-heading"
                // The gateway sends the latest five; the title says so, so a
                // request the owner sees is not "missing" from this list.
                title="Your latest requests"
              />
              {data.receipts == null ? (
                <p className="text-muted-foreground flex flex-wrap items-center gap-2 text-meta">
                  Recent requests were not provided.
                  <Button variant="outline" size="sm" onClick={retryStatus}>Retry recent requests</Button>
                </p>
              ) : receipts.length ? (
                <ul className="divide-y">
                  {receipts.map((receipt) => {
                    const capability = capabilityKeyForRequest(receipt.intent, undefined, data?.capabilities ?? []);
                    const row = data?.capabilities.find((item) => item.capability === capability);
                    const meta = capabilityMeta(row?.icon_key ?? capability);
                    const Icon = meta.icon;
                    const state = receiptWord(receipt.status);
                    return (
                      <li key={receipt.request_id}>
                        {/* The gateway sends the receipt link; a plain anchor loads Usage with it.
            Its name is its visible text (WCAG 2.5.3), so no aria-label. */}
                        <a
                          href={receipt.href}
                          className="group flex min-h-(--row-1) max-sm:min-h-(--row-phone-1) items-center gap-3 py-1.5"
                        >
                          <Icon
                            aria-hidden="true"
                            className="text-muted-foreground size-4 shrink-0"
                          />
                          <span
                            className="flex min-w-0 flex-1 items-center gap-3"
                          >
                            <span className="min-w-0 flex-1 truncate text-meta font-medium group-hover:underline">
                              {row ? capabilityLabel(row.capability, row.capability_title) : capability ? meta.label : "Request"}
                            </span>
                            {state ? (
                              <StateWord tone={state.tone} word={state.word} />
                            ) : null}
                            <span className="text-muted-foreground shrink-0 text-meta">
                              <RelativeTime
                                ts={receipt.created_at}
                                fallback=""
                              />
                            </span>
                          </span>
                        </a>
                      </li>
                    );
                  })}
                </ul>
              ) : (
                <p className="text-muted-foreground text-meta">
                  No requests yet.
                </p>
              )}
              {/* The next step follows the failure shown (red team round 2):
                  a spending limit is the owner's to lift, a gateway problem
                  is not the member's connection. */}
              {!requestsOnly ? <p className="text-muted-foreground mt-4 text-meta">
                {refusal ? (
                  `${askOwner(ownerName)} if you need paid models before the limit resets.`
                ) : modelVerdict.problems.length ? (
                  `${askOwner(ownerName)} if it does not recover.`
                ) : (
                  <>
                    App still not working?{" "}
                    <Link prefetch={false}
                      href="/"
                      className="text-link font-medium underline-offset-4 hover:underline"
                    >
                      Check your connection
                    </Link>
                  </>
                )}
              </p> : null}
            </section>
          </div>
        ) : <ErrorState thing={requestsOnly ? "your requests" : "your status"} onRetry={retryStatus} retrying={isFetching} />}
      </div>
    </div>
  );
}

export function StatusView() {
  const viewer = useViewer();
  return (
    <>
      {viewer.admin ? (
        <div className="flex min-w-0 flex-col gap-(--space-section)">
          <Suspense fallback={<Skeleton className="h-64 w-full" />}>
            <StatusClient />
          </Suspense>
          <MemberStatus requestsOnly />
        </div>
      ) : (
        <MemberStatus />
      )}
      <WhatsNew />
    </>
  );
}
