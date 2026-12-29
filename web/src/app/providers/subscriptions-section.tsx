"use client";

import Link from "next/link";
import { CopyButton } from "@/components/ui/copy-button";
import { Fragment, useEffect, useId, useState } from "react";
import { useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";

import reasoningSchema from "../../../../registry/defaults/reasoning.schema.json";
import { ListCard } from "@/components/product/list-card";
import { Callout } from "@/components/product/status-ui";
import { Button } from "@/components/ui/button";
import { OverflowMenu, OverflowMenuItem } from "@/components/ui/overflow-menu";
import { adminFetch, type ConnectionStatus } from "@/lib/api";
import { toast } from "@/lib/toast";
import { SubscriptionConnectDialog } from "./subscription-connect-dialog";
import { SubscriptionDisconnectDialog } from "./subscription-disconnect-dialog";
import { SubscriptionDetail, navigateSubscription, useSelectedSubscription } from "./subscription-detail";
import { PlanLimits, PlanThroughAzizam } from "./plan-usage";
import { RouteOrderEditor } from "./route-order-editor";
import { SubscriptionRow } from "./subscription-row";
import {
  routeChainLines,
  sameRouteChain,
  subscriptionLabel,
  subscriptionModelNames,
  type SubscriptionAction,
} from "./subscription-state";

export const SUBSCRIPTIONS_KEY = ["subscriptions"] as const;
const EFFORTS = reasoningSchema.properties.default_effort.enum.filter((effort): effort is string => effort !== null);
const SUBSCRIPTION_CHECK_KEY = ["subscription-check"] as const;

/** The subscriptions list. It always loads for the owner, so a kind that was never connected still has a row to connect from. */
export function useSubscriptions(enabled: boolean, live = false) {
  return useQuery({
    queryKey: SUBSCRIPTIONS_KEY,
    queryFn: async () => {
      const result = await adminFetch<{ subscriptions?: ConnectionStatus[] } | null>("/admin/api/subscriptions");
      if (!Array.isArray(result?.subscriptions)) throw new Error("Invalid subscriptions response.");
      return { subscriptions: result.subscriptions };
    },
    enabled,
    retry: false,
    // An open plan page keeps its numbers current by itself; numbers being asked for now show as soon as they are in.
    refetchInterval: (query) =>
      query.state.data?.subscriptions.some((sub) => sub.usage_read === "reading") ? 2_000 : live && 60_000,
  });
}

export function SubscriptionsSection({ enabled }: { enabled: boolean }) {
  const selected = useSelectedSubscription();
  const queryClient = useQueryClient();
  const { data, isError, refetch } = useSubscriptions(enabled, selected !== null);
  const [connecting, setConnecting] = useState<ConnectionStatus | null>(null);
  const [disconnecting, setDisconnecting] = useState<ConnectionStatus | null>(null);
  const [opened, setOpened] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const refresh = () => queryClient.invalidateQueries({ queryKey: SUBSCRIPTIONS_KEY });
  const check = useMutation({
    mutationKey: SUBSCRIPTION_CHECK_KEY,
    mutationFn: (sub: ConnectionStatus) =>
      adminFetch(`/admin/api/subscriptions/${encodeURIComponent(sub.kind)}/refresh-models`, { method: "POST", body: {} }),
    onSuccess: refresh,
    onError: (error, sub) =>
      toast.error(error instanceof Error ? error.message : `Could not check ${subscriptionLabel(sub)}. Try again.`),
  });
  const pendingCheckKinds = useMutationState({
    filters: { mutationKey: SUBSCRIPTION_CHECK_KEY, exact: true, status: "pending" },
    select: (mutation) => (mutation.state.variables as ConnectionStatus | undefined)?.kind,
  });

  const saveLevel = useMutation({
    mutationFn: ({ kind, top_effort }: { kind: string; top_effort: string | null }) => adminFetch(
      `/admin/api/subscriptions/${encodeURIComponent(kind)}/reasoning`,
      { method: "PATCH", body: { top_effort } },
    ),
    onSuccess: refresh,
    onError: (error) => toast.error(error instanceof Error ? error.message : "Could not save the reasoning level."),
  });

  const rows = data?.subscriptions;
  useEffect(() => {
    if (opened !== null && rows && !rows.some((sub) => sub.kind === opened && sub.status === "connected")) {
      setOpened(null);
    }
  }, [opened, rows]);

  if (!enabled) return null;
  if (isError && !rows) {
    return (
      <section aria-label="Subscriptions" className="space-y-3">
        <h2 className="text-label">Subscriptions</h2>
        {/* Not an alert: in an outage the page shows the one alert, and this section only says what it lacks. */}
        <p>Subscriptions couldn&apos;t load.</p>
        <Button size="sm" variant="outline" onClick={() => void refetch()}>Try again</Button>
      </section>
    );
  }
  if (!rows || rows.length === 0) return null;

  const isChecking = (sub: ConnectionStatus) => pendingCheckKinds.includes(sub.kind);
  const isExpanded = (sub: ConnectionStatus) => sub.status === "connected" && opened === sub.kind;
  const requestCheck = (sub: ConnectionStatus) => {
    if (!isChecking(sub)) check.mutate(sub);
  };

  function run(sub: ConnectionStatus, action: SubscriptionAction) {
    if (action === "connect" || action === "reconnect") setConnecting(sub);
    else if (action === "check") requestCheck(sub);
    else setOpened((current) => (current === sub.kind ? null : sub.kind));
  }

  return (
    <section className="space-y-3" aria-label="Subscriptions">
      {!selected && <h2 className="text-label">Subscriptions</h2>}
      {notice && (
        <Callout severity="attention" title="Disconnected here" as="div">
          <p>{notice}</p>
        </Callout>
      )}
      {selected !== null ? <SubscriptionDetail sub={rows.find((sub) => sub.kind === selected)} stale={isError}>
        {rows.filter((sub) => sub.kind === selected).map((sub) => <Fragment key={sub.kind}>
          <div className="flex flex-wrap gap-2">
            {sub.status === "connected"
              ? <>
                {sub.sign_in_ends_soon && <Button onClick={() => run(sub, "reconnect")}>Sign in again</Button>}
                {sub.opens !== "calls" && <Button variant="outline" disabled={isChecking(sub)} onClick={() => requestCheck(sub)}>{isChecking(sub) ? "Checking…" : "Check now"}</Button>}
              </>
              : sub.opens !== "calls" && <Button onClick={() => run(sub, "connect")}>{sub.status === "needs_reconnect" ? "Sign in again" : "Connect"}</Button>}
            {sub.status !== "not_connected" && sub.status !== "disconnected" && <Button variant="outline" onClick={() => setDisconnecting(sub)}>Disconnect</Button>}
          </div>
          <SubscriptionDetails sub={sub} subscriptions={rows}
            onTopEffortChange={(top_effort) => saveLevel.mutate({ kind: sub.kind, top_effort })}
            savingTopEffort={saveLevel.isPending && saveLevel.variables.kind === sub.kind} showRouteEditor />
          {check.isError && check.variables?.kind === sub.kind && <p role="alert">{check.error.message}</p>}
          {saveLevel.isError && saveLevel.variables?.kind === sub.kind && <p role="alert">{saveLevel.error.message}</p>}
          <section className="text-meta space-y-1">
            <h3 className="text-sm font-medium">Who can use this plan</h3>
            <p>
              {sub.access_plan_name ? `You, through your access plan “${sub.access_plan_name}”. ` : ""}
              Other people and apps can use it when their <Link href="/people/" className="underline underline-offset-2">access plan</Link> includes it.
            </p>
          </section>
        </Fragment>)}
      </SubscriptionDetail> : <ListCard label="Subscriptions">
        {rows.map((sub) => (
          <Fragment key={sub.kind}>
            <SubscriptionRow
              sub={sub}
              busy={isChecking(sub)}
              expanded={isExpanded(sub)}
              onAction={(action) => run(sub, action)}
              menu={
                sub.status === "not_connected" || sub.status === "disconnected" ? undefined : (
                  <OverflowMenu label={`Actions for ${subscriptionLabel(sub)}`}>
                    {sub.status === "connected" && sub.opens !== "calls" && !isChecking(sub) && (
                      <OverflowMenuItem onSelect={() => requestCheck(sub)}>Check now</OverflowMenuItem>
                    )}
                    <OverflowMenuItem danger onSelect={() => setDisconnecting(sub)}>
                      Disconnect
                    </OverflowMenuItem>
                  </OverflowMenu>
                )
              }
            />
            <li className="px-4 py-2"><a className="underline underline-offset-2"
              href={`/providers/?subscription=${encodeURIComponent(sub.kind)}`}
              onClick={(event) => { event.preventDefault(); navigateSubscription(sub.kind); }}>View {subscriptionLabel(sub)}</a></li>
            {isExpanded(sub) && (
              <li className="px-4 py-4"><SubscriptionDetails
                sub={sub}
                subscriptions={rows}
                onTopEffortChange={(top_effort) => saveLevel.mutate({ kind: sub.kind, top_effort })}
                savingTopEffort={saveLevel.isPending && saveLevel.variables.kind === sub.kind}
                onCheck={isChecking(sub) ? undefined : () => requestCheck(sub)}
              /></li>
            )}
          </Fragment>
        ))}
      </ListCard>}
      {connecting && (
        <SubscriptionConnectDialog
          open
          onOpenChange={(open) => !open && setConnecting(null)}
          kind={connecting}
          current={connecting}
          reconnect={connecting.status === "needs_reconnect" || connecting.status === "connected"}
          onConnected={() => {
            setNotice(null);
            toast.success(`${subscriptionLabel(connecting)} connected.`);
            void refresh();
          }}
        />
      )}
      {disconnecting && (
        <SubscriptionDisconnectDialog
          open
          onOpenChange={(open) => !open && setDisconnecting(null)}
          sub={disconnecting}
          onDisconnected={(view) => {
            const name = disconnecting.display_name || disconnecting.kind;
            setNotice(
              view.revoked_upstream === false
                ? `${name} could not be reached, so end the sign-in in ${name}'s settings too.`
                : null,
            );
            toast.success(`${subscriptionLabel(disconnecting)} disconnected.`);
            void refresh();
          }}
        />
      )}
    </section>
  );
}

/**
 * The models one connected subscription offers, with the reasoning efforts each advertises, the name that pins a
 * request to it, and the steps a plain-name request walks (read-only, from the router's own chain).
 */
export function SubscriptionDetails({
  sub,
  subscriptions,
  onTopEffortChange,
  savingTopEffort = false,
  onCheck,
  showRouteEditor = false,
}: {
  sub: ConnectionStatus;
  subscriptions: ConnectionStatus[];
  onTopEffortChange?: (effort: string | null) => void;
  savingTopEffort?: boolean;
  onCheck?: () => void;
  showRouteEditor?: boolean;
}) {
  const [now, setNow] = useState(Date.now);
  const [showAllModels, setShowAllModels] = useState(false);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 30_000);
    return () => clearInterval(timer);
  }, []);
  const levelId = useId();
  const modelsId = useId();
  const topEffortIndex = EFFORTS.indexOf(sub.top_effort ?? "");
  const unknownTopEffort = !!sub.top_effort && topEffortIndex < 0;
  const levels = EFFORTS.filter((effort) => effort === sub.top_effort || sub.model_details?.some(
    (model) => model.efforts.includes(effort),
  ));
  const efforts = new Map((sub.model_details ?? []).map((model) => [model.slug, model.efforts]));
  // The router reads only the levels it knows, in their order; an unknown word never decides the level used.
  const knownEfforts = new Map((sub.model_details ?? []).map(
    (model) => [model.slug, EFFORTS.filter((effort) => model.efforts.includes(effort))],
  ));
  const pins = new Map((sub.routes ?? []).map((route) => [route.logical_model, route.id]));
  const chains = new Map((sub.model_chains ?? []).map((chain) => [chain.slug, chain]));
  const slugs = subscriptionModelNames(sub) ?? [];
  const hasLevelWarning = (slug: string) => topEffortIndex >= 0 &&
    !!knownEfforts.get(slug)?.length &&
    !knownEfforts.get(slug)!.some((effort) => EFFORTS.indexOf(effort) <= topEffortIndex);
  // A model with a warning is never behind the button.
  const firstModels = new Set(slugs.filter(hasLevelWarning));
  for (const slug of slugs) {
    if (firstModels.size >= 5) break;
    firstModels.add(slug);
  }
  const canCollapse = showRouteEditor && firstModels.size < slugs.length;
  const shown = slugs.map((slug) => chains.get(slug)).filter((chain) => chain !== undefined);
  // One list for all models when every model walks the same steps; otherwise one list under each model.
  const shared =
    shown.length > 1 && shown.length === slugs.length && shown.every((chain) => !chain.direct && chain.steps.length > 0 && sameRouteChain(chain, shown[0]))
      ? shown[0]
      : null;
  const walked = shown.some((chain) => !chain.direct && chain.steps.length > 0);
  const fallback = shown.some((chain) => !chain.direct && chain.steps.some((step) => step.paid_fallback));
  const steps = (label: string, lines: string[]) => (
    <ol aria-label={label} className="text-muted-foreground space-y-0.5">
      {lines.map((line) => (
        <li key={line}>{line}</li>
      ))}
    </ol>
  );
  return (
    <div className="text-meta space-y-6">
      {(sub.status === "connected" || sub.status === "needs_reconnect") && (
        <>
          <PlanLimits sub={sub} now={now} />
          <PlanThroughAzizam sub={sub} now={now} />
        </>
      )}
      {sub.opens === "calls" ? (
        <section aria-label="Live calls" role="group" className="space-y-2">
          <h3 className="text-sm font-medium">Live calls</h3>
          <p>
            Apps can open live voice calls on this plan. The sound goes directly between the person&apos;s device
            and {sub.display_name || sub.kind}, so Azizam counts the calls but not their length.
            {!showRouteEditor && (
              <>
                {" "}Choose who can open them in{" "}
                <Link href="/people/" className="underline underline-offset-2">access plans</Link>.
              </>
            )}
          </p>
        </section>
      ) : <section aria-label="Models" role="group" className="space-y-2">
      <h3 className="text-sm font-medium">Models</h3>
      {slugs.length > 0 ? (
        <p>
          {slugs.length} {slugs.length === 1 ? "model" : "models"}.
          {/* The plan's own page says it under "Who can use this plan". */}
          {!showRouteEditor && (
            <>
              {" "}Choose who can use them in{" "}
              <Link href="/people/" className="underline underline-offset-2">
                access plans
              </Link>
              .
            </>
          )}
        </p>
      ) : (
        <>
          <p>{sub.models != null ? "No models listed." : "No model list yet."}</p>
          {sub.status === "connected" && sub.models == null && onCheck && (
            <Button size="sm" variant="outline" onClick={onCheck}>Check now</Button>
          )}
        </>
      )}
      {sub.status === "connected" && (
        <div className="space-y-1">
          <label htmlFor={levelId} className="block">Top reasoning level</label>
          <select
            id={levelId}
            value={sub.top_effort ?? ""}
            // aria-disabled, not disabled: a disabled control drops keyboard focus while the save runs.
            aria-disabled={savingTopEffort}
            onChange={(event) => {
              if (!savingTopEffort) onTopEffortChange?.(event.target.value || null);
            }}
            className="border-input rounded-control min-h-11 border bg-background px-3 py-2"
          >
            <option value="">No limit</option>
            {unknownTopEffort && <option value={sub.top_effort!} disabled>Unrecognized level: {sub.top_effort}</option>}
            {levels.map((effort) => <option key={effort} value={effort}>{effort}</option>)}
          </select>
          <p role="status" data-testid="top-effort-status" className="text-meta text-muted-foreground">
            {savingTopEffort ? "Saving…" : ""}
          </p>
        </div>
      )}
      {pins.size > 0 && (
        <p className="text-muted-foreground">Use the pinned name to send requests only through this subscription, never through another connection or paid key.</p>
      )}
      {slugs.length > 0 && (
        <ul id={modelsId} className="min-w-0 divide-y" aria-label={`Models of ${subscriptionLabel(sub)}`}>
          {slugs.map((slug) => (
            <li key={slug} hidden={canCollapse && !showAllModels && !firstModels.has(slug)} className="min-w-0 space-y-1 py-2">
              <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
                <div className="min-w-0 basis-full sm:flex-1">
                  <p className="text-foreground font-mono break-all">{slug}</p>
                  {!!efforts.get(slug)?.length && (
                    <p className="text-muted-foreground break-words">Reasoning: {efforts.get(slug)!.join(", ")}</p>
                  )}
                </div>
                {pins.has(slug) && (
                  <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1 sm:justify-end">
                    <span className="min-w-0 flex-1 font-mono wrap-anywhere select-all sm:text-right">
                      {pins.get(slug)!.split("/").map((part, index) => <Fragment key={index}>{index > 0 && <>/<wbr /></>}{part}</Fragment>)}
                    </span>
                    <CopyButton variant="ghost" className="shrink-0" value={pins.get(slug)!}
                      aria-label={`Copy the pinned name for ${slug}`} />
                  </div>
                )}
                {showRouteEditor && sub.routes?.find((route) => route.logical_model === slug) && (() => {
                  const route = sub.routes!.find((item) => item.logical_model === slug)!;
                  return <RouteOrderEditor serviceId={route.service_id} modelId={route.model_id} compact />;
                })()}
              </div>
              {hasLevelWarning(slug) ? (
                <p className="text-muted-foreground break-words">
                  Uses {knownEfforts.get(slug)![0]}: this model has no level at or below {sub.top_effort}.
                </p>
              ) : null}
              {!shared && chains.has(slug) && steps(`Steps for ${slug}`, routeChainLines(chains.get(slug)!, subscriptions))}
            </li>
          ))}
        </ul>
      )}
      {canCollapse && (
        <Button size="sm" variant="outline" aria-expanded={showAllModels} aria-controls={modelsId} onClick={() => setShowAllModels((open) => !open)}>
          {showAllModels ? "Show fewer" : `Show all ${slugs.length} models`}
        </Button>
      )}
      {shared && (
        <div className="space-y-1">
          <p>Every model walks these steps when a request uses its plain name:</p>
          {steps("Steps for every model", routeChainLines(shared, subscriptions))}
        </div>
      )}
      {walked && (
        <p className="text-muted-foreground">
          This order is for someone whose access plans include every step. A request skips the steps that the
          person&apos;s or the app&apos;s access plan leaves out.
          {fallback ? " If a paid key ends up first for someone, it is used directly, not as a fallback." : ""}
        </p>
      )}
      </section>}
    </div>
  );
}
