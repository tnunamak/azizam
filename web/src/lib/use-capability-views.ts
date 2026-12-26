"use client";

import { useQuery } from "@tanstack/react-query";
import { api, ApiError, queryKeys } from "@/lib/api";
import { networkFetch } from "@/lib/network-error";
import { engineShortName } from "@/lib/health-presentation";
import { useOptionalProviderStatus } from "@/lib/provider-status";
import {
  capabilityView,
  requestCapability,
  verdictFor,
  type CapabilityView,
  type EngineSignal,
  type RequestSignal,
  type Verdict,
} from "@/lib/capability-state";
import { homeApi, type HomeSnapshot } from "@/app/_home/home-api";
import { appPlumbingCapabilities, capabilityLabelFor } from "@/lib/terms";

export function capabilityLabel(key: string, title?: string | null): string {
  return title ?? capabilityLabelFor(key) ?? key;
}

export interface ActivityRecord {
  receipt?: {
    request_id?: string;
    status?: string;
    backend?: string;
    intent?: string;
    path?: string;
    remote?: boolean;
    warnings?: string[];
    stt?: { failure?: { of_request?: boolean } };
    app_profile?: string;
  };
  created_at?: number;
  person_label?: string;
  app_label?: string;
}

/** The newest household requests. The API pages by 50; counts say so. */
export const ACTIVITY_SAMPLE = 50;

export function useActivitySample(enabled: boolean) {
  return useQuery({
    queryKey: ["status", "recent-requests"],
    enabled,
    queryFn: async (): Promise<ActivityRecord[]> => {
      const response = await networkFetch(
        `/admin/api/activity/requests?limit=${ACTIVITY_SAMPLE}`,
        { credentials: "same-origin" },
      );
      if (!response.ok) throw new ApiError(
          "recent_requests_failed",
          "Recent requests could not be loaded.",
          response.status,
        );
      const payload = (await response.json()) as { records?: ActivityRecord[] };
      return payload.records ?? [];
    },
    retry: false,
  });
}

/** API identity wins over legacy intent/path classification; drawings never identify work. */
export function capabilityKeyForRequest(
  intent: string | null | undefined,
  path: string | null | undefined,
  rows: ReadonlyArray<Pick<HomeSnapshot["capabilities"][number], "capability" | "intent">> = [],
): string | null {
  return (intent ? rows.find((row) => row.intent === intent)?.capability : undefined)
    ?? requestCapability(intent, path);
}

export function requestsFromActivity(
  records: ActivityRecord[],
  rows: HomeSnapshot["capabilities"] = [],
): RequestSignal[] {
  return records.flatMap((record) =>
    typeof record.created_at === "number"
      ? [
          {
            capability: capabilityKeyForRequest(record.receipt?.intent, record.receipt?.path, rows),
            status: String(record.receipt?.status ?? ""),
            at: record.created_at,
            remote: record.receipt?.remote ?? null,
            warnings: record.receipt?.warnings ?? null,
            ofRequest: record.receipt?.stt?.failure?.of_request === true,
          },
        ]
      : [],
  );
}

export function requestsFromHome(home: HomeSnapshot | undefined): RequestSignal[] {
  return (home?.receipts ?? []).flatMap((receipt) => {
    const raw = receipt as typeof receipt & {
      remote?: boolean;
      warnings?: string[];
      stt?: { failure?: { of_request?: boolean } };
    };
    const at = receipt.accepted_at_ms
      ? receipt.accepted_at_ms / 1000
      : (receipt._stored_at ?? null);
    return at == null
      ? []
      : [
          {
            capability: capabilityKeyForRequest(receipt.intent, receipt.path, home?.capabilities ?? []),
            status: String(receipt.status ?? ""),
            at,
            remote: raw.remote ?? null,
            warnings: raw.warnings ?? null,
            ofRequest: raw.stt?.failure?.of_request === true,
          },
        ];
  });
}

export interface CapabilityViewsResult {
  home: HomeSnapshot | undefined;
  views: CapabilityView[];
  verdict: Verdict;
  requests: RequestSignal[];
  isPending: boolean;
  isError: boolean;
  /** What the capability read threw, for a page that groups failures into one outage. */
  error: unknown;
  /** The health data behind owner views failed to load; views fall back to the member model. */
  ownerHealthMissing: boolean;
  /** The owner's health check request itself failed. */
  ownerHealthError: boolean;
  refetch: () => void;
  isFetching: boolean;
}

/**
 * Every surface's capability states, for the person looking. Owners add the
 * engine, provider and household request evidence; members use their own.
 */
export function useCapabilityViews(
  owner: boolean,
  options: { deferOwnerChecks?: boolean } = {},
): CapabilityViewsResult {
  // The shell asks on every page, but the page's own data matters first: while
  // deferred, the owner's engine, provider and request checks wait and the
  // verdict stays "pending", so the pill reads "Checking" rather than guessing.
  const deferred = owner && options.deferOwnerChecks === true;
  const ownerChecks = owner && !deferred;
  const {
    data: homeData,
    isPending: homePending,
    isError: homeError,
    error: homeFailure,
    refetch: refetchHome,
    isFetching: homeFetching,
  } = useQuery({
    queryKey: ["account", "home"],
    queryFn: homeApi.home,
    // Readiness evidence expires after 15 minutes; refresh it while the page stays open.
    refetchInterval: 60_000,
  });
  const {
    data: statusData,
    isError: statusError,
    refetch: refetchStatus,
    isFetching: statusFetching,
  } = useQuery({
    queryKey: queryKeys.status,
    queryFn: api.status,
    enabled: ownerChecks,
    refetchInterval: 60_000,
  });
  const { data: registryData } = useQuery({
    queryKey: queryKeys.serviceRegistry,
    queryFn: api.services.registry,
    enabled: ownerChecks,
  });
  const providers = useOptionalProviderStatus(ownerChecks);
  const activity = useActivitySample(ownerChecks);
  const home =
    homeData && homeData.authenticated
      ? (homeData as HomeSnapshot)
      : undefined;
  const now = Date.now() / 1000;
  const providerIds = new Set(
    providers.state === "ready" ? providers.providers.map((item) => item.id) : [],
  );
  const unreachable = new Set(
    providers.state === "ready"
      ? providers.providers
          .filter((item) => item.enabled === true && item.reachable === false)
          .map((item) => item.id)
      : [],
  );
  const health = statusData?.current_health;
  const backendChecks = new Map(
    (statusData?.backends ?? []).map((backend) => [
      backend.service_id ?? backend.key ?? "",
      (backend as { observed_at_s?: number | null }).observed_at_s ?? null,
    ]),
  );
  const engines: EngineSignal[] | undefined =
    owner && health?.observation_available
      ? health.services.map((service) => ({
          serviceId: service.service_id,
          name: engineShortName(registryData?.services[service.service_id], service),
          labels: service.capability_labels ?? (service.capability_title ? [service.capability_title] : []),
          enabled: service.enabled,
          observation: unreachable.has(service.service_id) ? "down" : service.observation,
          tone: unreachable.has(service.service_id) ? "bad" : service.tone,
          inUse: service.in_use ?? null,
          startsOnDemand: service.starts_on_demand === true,
          lastError: service.last_error,
          isProvider: providerIds.has(service.service_id),
          checkedAt: backendChecks.get(service.service_id) ?? null,
        }))
      : undefined;
  const requests = owner && activity.data ? requestsFromActivity(activity.data, home?.capabilities ?? []) : requestsFromHome(home);
  // A member's summary covers what they use; embeddings and decisions are
  // what their apps use behind the scenes, so they never read "Document search down".
  const rows = (
    home ? home.capabilities : []
  ).filter(
    (row) => owner || !appPlumbingCapabilities.has(row.capability),
  );
  const views = rows.map((row) => {
    const key = row.capability;
    return capabilityView(
      {
        key,
        label: capabilityLabel(key, row.capability_title),
        matchLabels: [row.capability_title ?? "", capabilityLabelFor(key) ?? ""].filter(Boolean),
        status: row.status,
        reason_code: row.reason_code,
        available: row.available,
        evidence: row.availability?.evidence ?? null,
        message: row.availability?.message ?? null,
        resumesAt: row.availability?.resumes_at ?? null,
      },
      { now, engines, requests },
    );
  });
  return {
    home,
    views,
    verdict: verdictFor(views),
    requests,
    isPending: homePending || deferred,
    isError: homeError,
    error: homeFailure,
    ownerHealthMissing: owner && (statusError || !health?.observation_available),
    ownerHealthError: owner && statusError,
    refetch: () => {
      void refetchHome();
      if (owner) {
        void refetchStatus();
        void activity.refetch();
        providers.refetch();
      }
    },
    isFetching: homeFetching || statusFetching,
  };
}
