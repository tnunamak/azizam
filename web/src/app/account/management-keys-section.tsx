"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { SettingRow, SettingsSection } from "@/components/product/setting-row";
import { SecretReveal } from "@/components/product/secret-reveal";
import { RelativeTime } from "@/components/product/relative-time";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Spinner } from "@/components/ui/spinner";
import { useViewer } from "@/components/shell/session";
import { toast } from "@/lib/toast";
import {
  accountApi,
  type ManagementKey,
  type MintedManagementKey,
} from "@/lib/account-api";
import {
  ACCESS_CHOICES,
  DEFAULT_EXPIRY_DAYS,
  EXPIRY_CHOICES,
  accessLabel,
  keyState,
  lifetimeHelp,
  managementKeyError,
  revokeEffect,
  type KeyAccess,
  type KeyLifetime,
} from "@/lib/management-keys";

export const managementKeysKey = ["account", "management-keys"] as const;

/**
 * A person's own management keys: a script or an agent that holds one can do
 * what they do in the dashboard (docs/design/HEADLESS_MANAGEMENT_KEYS.md).
 * Every signed-in person can make them. Signing out everywhere does not end them; revoke them here.
 */
export function ManagementKeysSection() {
  const queryClient = useQueryClient();
  const [making, setMaking] = useState(false);
  const [ending, setEnding] = useState<ManagementKey | null>(null);
  const [changing, setChanging] = useState<ManagementKey | null>(null);
  const { data, isPending, isError } = useQuery({
    queryKey: managementKeysKey,
    queryFn: accountApi.managementKeys,
  });
  const revoke = useMutation({
    mutationFn: (key: ManagementKey) => accountApi.revokeManagementKey(key.id),
    onSuccess: (_result, key) => {
      toast.success(`Revoked “${key.display_name}”.`);
      void queryClient.invalidateQueries({ queryKey: managementKeysKey });
    },
    onError: (failure) => {
      toast.error(managementKeyError(failure, "The key wasn’t revoked. Try again."));
      void queryClient.invalidateQueries({ queryKey: managementKeysKey });
    },
  });
  return (
    <SettingsSection
      id="management-keys"
      title="Management keys"
      description={
        <>
          Let a script or an agent do what you do in this dashboard, with a key.{" "}
          <a className="underline" href="/docs#your-account">
            See every action
          </a>
        </>
      }
      action={
        <Button size="md" variant="outline" onClick={() => setMaking(true)}>
          Make a key
        </Button>
      }
    >
      {isPending ? (
        <div
          role="status"
          aria-label="Loading your management keys"
          aria-busy="true"
          className="p-4"
        >
          <Skeleton className="h-10 w-full" />
        </div>
      ) : isError ? (
        <SettingRow
          label="Your keys could not be loaded"
          description="Reload the page to try again."
        />
      ) : data.length === 0 ? (
        <SettingRow
          label="No management keys yet"
          description="Make one when a script or an agent needs to manage things for you."
          wrapDescription
        />
      ) : (
        data.map((key) => (
          <KeyRow
            key={key.id}
            item={key}
            onChange={() => setChanging(key)}
            onRevoke={() => setEnding(key)}
          />
        ))
      )}
      <MakeKeyDialog open={making} onOpenChange={setMaking} />
      {changing ? <ChangeExpiryDialog item={changing} onClose={() => setChanging(null)} /> : null}
      <ConfirmDialog
        open={ending !== null}
        onOpenChange={(open) => {
          if (!open) setEnding(null);
        }}
        title={`Revoke “${ending?.display_name ?? ""}”?`}
        description={`${revokeEffect(ending?.access ?? null)} You can’t undo this.`}
        confirmLabel="Revoke key"
        onConfirm={async () => {
          if (ending) await revoke.mutateAsync(ending).catch(() => {});
        }}
      />
    </SettingsSection>
  );
}

function KeyRow({
  item,
  onChange,
  onRevoke,
}: {
  item: ManagementKey;
  onChange: () => void;
  onRevoke: () => void;
}) {
  const state = keyState(item);
  return (
    <SettingRow
      label={item.display_name}
      wrapDescription
      description={
        <>
          {accessLabel(item.access)} · Made <RelativeTime ts={item.created_at} />
          {item.expires_at ? (
            <>
              {" "}
              · {state === "expired" ? "Expired" : "Expires"}{" "}
              <RelativeTime ts={item.expires_at} />
            </>
          ) : (
            " · Never expires"
          )}{" "}
          · Last used <RelativeTime ts={item.last_used_at} fallback="never" />
        </>
      }
      control={
        state === "active" ? (
          <div className="flex flex-wrap gap-2">
            <Button
              size="md"
              variant="ghost"
              aria-label={`Change expiry of ${item.display_name}`}
              onClick={onChange}
            >
              Change expiry
            </Button>
            <Button
              size="md"
              variant="outline"
              aria-label={`Revoke ${item.display_name}`}
              onClick={onRevoke}
            >
              Revoke
            </Button>
          </div>
        ) : (
          <span className="text-muted-foreground text-meta">
            {state === "revoked" ? "Revoked" : "Expired"}
          </span>
        )
      }
    />
  );
}

function LifetimeField({
  days,
  onChange,
}: {
  days: KeyLifetime;
  onChange: (days: KeyLifetime) => void;
}) {
  return (
    <Field label="Lasts for" help={lifetimeHelp(days)}>
      <Select
        value={String(days)}
        onValueChange={(value) => onChange(value === "never" ? value : Number(value))}
      >
        <SelectTrigger aria-label="Lasts for">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {EXPIRY_CHOICES.map((choice) => (
            <SelectItem key={choice.days} value={String(choice.days)}>
              {choice.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </Field>
  );
}

function ChangeExpiryDialog({ item, onClose }: { item: ManagementKey; onClose: () => void }) {
  const queryClient = useQueryClient();
  const [days, setDays] = useState<KeyLifetime>(DEFAULT_EXPIRY_DAYS);
  const change = useMutation({
    mutationFn: () => accountApi.changeManagementKeyExpiry(item.id, days),
    onSuccess: () => {
      toast.success(`Changed how long “${item.display_name}” lasts.`);
      onClose();
    },
    onSettled: () => void queryClient.invalidateQueries({ queryKey: managementKeysKey }),
  });
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <form
          className="grid gap-4"
          onSubmit={(event) => {
            event.preventDefault();
            change.mutate();
          }}
        >
          <DialogHeader>
            <DialogTitle>Change expiry of “{item.display_name}”</DialogTitle>
            <DialogDescription>
              The key stays the same, so whatever uses it keeps working. The new time counts from now.
            </DialogDescription>
          </DialogHeader>
          <LifetimeField days={days} onChange={setDays} />
          {change.isError ? (
            <p role="alert" className="text-destructive text-meta">
              {managementKeyError(change.error, "The expiry wasn’t changed. Try again.")}
            </p>
          ) : null}
          <DialogFooter>
            <Button type="button" size="md" variant="ghost" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" size="md" disabled={change.isPending}>
              {change.isPending && <Spinner className="size-4" />}
              Save
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function PowerList({ title, items }: { title: string; items: string[] }) {
  return (
    <div className="grid content-start gap-1">
      <p className="font-medium">{title}</p>
      <ul aria-label={title} className="text-muted-foreground list-disc space-y-1 pl-5">
        {items.map((item) => (
          <li key={item}>{item}</li>
        ))}
      </ul>
    </div>
  );
}

function MakeKeyDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const isOwner = useViewer().role === "owner";
  const choices = ACCESS_CHOICES.filter((choice) => isOwner || !choice.ownerOnly);
  const [name, setName] = useState("");
  const [access, setAccess] = useState<KeyAccess>("manage");
  const [days, setDays] = useState<KeyLifetime>(DEFAULT_EXPIRY_DAYS);
  const [made, setMade] = useState<MintedManagementKey | null>(null);
  const details = choices.find((choice) => choice.value === access)?.details;
  const make = useMutation({
    mutationFn: accountApi.mintManagementKey,
    gcTime: 0, // the minted secret must not outlive the dialog in the query cache
    onSuccess: (key) => {
      setMade(key);
      void queryClient.invalidateQueries({ queryKey: managementKeysKey });
    },
  });
  function reset() {
    setName("");
    setAccess("manage");
    setDays(DEFAULT_EXPIRY_DAYS);
    setMade(null);
    make.reset();
  }
  function close(next: boolean) {
    // The secret is on screen once: only "I’ve saved it" closes that step.
    if (!next && made) return;
    onOpenChange(next);
    if (!next) reset();
  }
  function saved() {
    reset();
    onOpenChange(false);
  }
  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent
        className="max-h-[calc(100dvh-2rem)] overflow-y-auto"
        showCloseButton={!made}
        onInteractOutside={(event) => made && event.preventDefault()}
        onEscapeKeyDown={(event) => made && event.preventDefault()}
      >
        {made ? (
          <>
            <DialogHeader>
              <DialogTitle>Your new key</DialogTitle>
              <DialogDescription>
                “{made.display_name}” · {accessLabel(made.access)}.
              </DialogDescription>
            </DialogHeader>
            <SecretReveal
              secret={made.api_key}
              label="Management key"
              onSaved={saved}
              note="Keep it somewhere private. Anyone who holds it can act as you, within its access."
            />
          </>
        ) : (
          <form
            className="grid gap-4"
            onSubmit={(event) => {
              event.preventDefault();
              make.mutate({ name: name.trim(), access, expires_in_days: days });
            }}
          >
            <DialogHeader>
              <DialogTitle>Make a management key</DialogTitle>
              <DialogDescription>
                A script or an agent with this key acts as you.
              </DialogDescription>
            </DialogHeader>
            <Field label="Key name" help="Say what will use it, such as “Build agent”.">
              <Input
                value={name}
                maxLength={80}
                autoComplete="off"
                onChange={(event) => setName(event.target.value)}
              />
            </Field>
            <fieldset className="grid gap-2">
              <legend className="text-sm font-medium">Access</legend>
              <RadioGroup
                value={access}
                onValueChange={(value) => setAccess(value as KeyAccess)}
                aria-label="Access"
              >
                {choices.map((choice) => (
                  <div key={choice.value} className="flex items-start gap-3">
                    <RadioGroupItem
                      id={`mk-access-${choice.value}`}
                      value={choice.value}
                      className="mt-1"
                    />
                    <Label htmlFor={`mk-access-${choice.value}`} className="grid gap-0.5">
                      <span>{choice.label}</span>
                      <span className="text-muted-foreground text-meta font-normal">
                        {choice.line}
                      </span>
                    </Label>
                  </div>
                ))}
              </RadioGroup>
              {details ? (
                <div className="text-meta grid gap-3 rounded-lg border p-3 sm:grid-cols-2">
                  <PowerList title="This key can" items={details.can} />
                  <PowerList title="This key can’t" items={details.cannot} />
                  <p className="text-muted-foreground sm:col-span-2">{details.note}</p>
                </div>
              ) : null}
            </fieldset>
            <LifetimeField days={days} onChange={setDays} />
            {make.isError ? (
              <p role="alert" className="text-destructive text-meta">
                {managementKeyError(make.error, "The key wasn’t made. Try again.")}
              </p>
            ) : null}
            <DialogFooter>
              <Button type="button" size="md" variant="ghost" onClick={() => close(false)}>
                Cancel
              </Button>
              <Button type="submit" size="md" disabled={!name.trim() || make.isPending}>
                {make.isPending && <Spinner className="size-4" />}
                Make key
              </Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}
