"use client";
import { useEffect, useState, type ReactNode } from "react";
import { StateWord } from "@/components/product/status-ui";
import type { ConnectionStatus } from "@/lib/api";
import { formatRelativeTime } from "@/lib/format";
import { subscriptionLabel, subscriptionRowState } from "./subscription-state";

export function useSelectedSubscription() {
  const [kind, setKind] = useState<string | null>(null);
  useEffect(() => {
    const read = () => setKind(new URLSearchParams(window.location.search).get("subscription"));
    read();
    window.addEventListener("popstate", read);
    return () => window.removeEventListener("popstate", read);
  }, []);
  return kind;
}
export function navigateSubscription(kind: string | null) {
  window.history.pushState({}, "", kind === null ? "/providers/" : `/providers/?subscription=${encodeURIComponent(kind)}`);
  window.dispatchEvent(new PopStateEvent("popstate"));
}
export function SubscriptionDetail({ sub, children, stale }: { sub?: ConnectionStatus; children?: ReactNode; stale: boolean }) {
  const state = sub && subscriptionRowState(sub);
  return <div className="space-y-6">
    <a className="text-meta underline underline-offset-2" href="/providers/" onClick={(event) => { event.preventDefault(); navigateSubscription(null); }}>Back to Providers</a>
    <div className="space-y-1">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <h2 className="text-title">{sub ? subscriptionLabel(sub) : "Plan not found"}</h2>
        {state && <StateWord tone={state.tone} word={state.word} />}
      </div>
      {sub && state && <p className="text-meta text-muted-foreground">
        {state.state === "ready" ? sub.account_email : state.detail}
        {sub.last_ok_at ? `${state.state === "ready" && !sub.account_email ? "" : " · "}Last answered ${formatRelativeTime(sub.last_ok_at)}` : ""}
      </p>}
    </div>
    {stale && <p role="alert">Status could not refresh. Showing previously loaded data.</p>}
    {sub && children}
  </div>;
}
