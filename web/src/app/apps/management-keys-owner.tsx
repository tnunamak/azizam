"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { SettingRow, SettingsSection } from "@/components/product/setting-row";
import { RelativeTime } from "@/components/product/relative-time";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { adminFetch, type Credential } from "@/lib/api";
import { peopleApi } from "@/app/people/people-api";
import { toast } from "@/lib/toast";
import { accessLabel, keyState, managementKeyError } from "@/lib/management-keys";

const ownerKeysKey = ["admin", "management-keys"] as const;

/** A person's control-plane key: made for a person, with manage or read access. */
function isManagementKey(credential: Credential): boolean {
  return (
    credential.subject_kind === "user" &&
    credential.scopes.some((scope) => scope === "manage" || scope === "read")
  );
}

/**
 * The owner's view of everyone's management keys, each revocable. The list is
 * the gateway's credential list, narrowed to keys that act as a person.
 */
export function ManagementKeysOwnerSection() {
  const queryClient = useQueryClient();
  const [ending, setEnding] = useState<Credential | null>(null);
  const keys = useQuery({
    queryKey: ownerKeysKey,
    queryFn: () =>
      adminFetch<{ credentials: Credential[] }>("/admin/api/credentials").then((r) =>
        r.credentials.filter(isManagementKey),
      ),
  });
  const people = useQuery({ queryKey: ["admin", "people"], queryFn: peopleApi.people });
  const nameOf = (id: string) => {
    const person = people.data?.people.find((item) => item.id === id);
    return person?.name || person?.email || "Someone";
  };
  const revoke = useMutation({
    mutationFn: (key: Credential) =>
      adminFetch(`/admin/api/credentials/${encodeURIComponent(key.id)}`, { method: "DELETE" }),
    onSuccess: (_result, key) => {
      toast.success(`Revoked “${key.display_name}”.`);
    },
    onError: (failure) => {
      toast.error(managementKeyError(failure, "The key wasn’t revoked. Try again."));
    },
    onSettled: () => void queryClient.invalidateQueries({ queryKey: ownerKeysKey }),
  });
  return (
    <SettingsSection
      id="management-keys"
      title="Management keys"
      description="Keys that let a script or an agent act as a person. Revoke any of them here."
    >
      {keys.isPending ? (
        <div role="status" aria-label="Loading management keys" aria-busy="true" className="p-4">
          <Skeleton className="h-10 w-full" />
        </div>
      ) : keys.isError ? (
        <SettingRow
          label="Management keys could not be loaded"
          description="Reload the page to try again."
        />
      ) : keys.data.length === 0 ? (
        <SettingRow
          label="No management keys"
          description="People make them on their own settings page."
          wrapDescription
        />
      ) : (
        keys.data.map((key) => {
          const state = keyState({
            revoked_at: key.revoked_at,
            active:
              key.revoked_at === null &&
              (key.expires_at === null || key.expires_at * 1000 > Date.now()),
          });
          return (
            <SettingRow
              key={key.id}
              label={`${key.display_name} · ${nameOf(key.subject_id)}`}
              wrapDescription
              description={
                <>
                  {accessLabel(key.scopes.find((s) => s === "manage" || s === "read") ?? null)} ·
                  Made <RelativeTime ts={key.created_at} /> · Last used{" "}
                  <RelativeTime ts={key.last_used_at} fallback="never" />
                </>
              }
              control={
                state === "active" ? (
                  <Button
                    size="md"
                    variant="outline"
                    aria-label={`Revoke ${key.display_name}`}
                    onClick={() => setEnding(key)}
                  >
                    Revoke
                  </Button>
                ) : (
                  <span className="text-muted-foreground text-meta">
                    {state === "revoked" ? "Revoked" : "Expired"}
                  </span>
                )
              }
            />
          );
        })
      )}
      <ConfirmDialog
        open={ending !== null}
        onOpenChange={(open) => {
          if (!open) setEnding(null);
        }}
        title={`Revoke “${ending?.display_name ?? ""}”?`}
        description={`Anything using this key stops working right away. It acts as ${
          ending ? nameOf(ending.subject_id) : "its person"
        }. You can’t undo this.`}
        confirmLabel="Revoke key"
        onConfirm={async () => {
          if (ending) await revoke.mutateAsync(ending).catch(() => {});
        }}
      />
    </SettingsSection>
  );
}
