"use client";

import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { CopyField } from "@/components/product/copy-field";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { adminFetch } from "@/lib/api";
import { toast } from "@/lib/toast";

interface SignedNames {
  /** The program whose signed names this app may send, or null when it names nobody. */
  program: string | null;
  programs: { id: string; label: string; needs: string }[];
  /** The settings to copy into the app, with a new secret. Only in the answer that made it. */
  settings?: Record<string, string>;
}

const path = (appId: string) => `/admin/api/apps/${encodeURIComponent(appId)}/signed-names`;

/** The owner lets a shared app say who is using it, so what a person makes there is in their own Library. */
export function SignedNamesDialog({
  app,
  appName,
  onClose,
  onChanged,
  onCloseAutoFocus,
}: {
  app: { id: string } | null;
  appName: string;
  onClose: () => void;
  onChanged: () => void;
  onCloseAutoFocus?: (event: Event) => void;
}) {
  return (
    <Dialog open={app !== null} onOpenChange={(open) => !open && onClose()}>
      <DialogContent onCloseAutoFocus={onCloseAutoFocus}>
        {app ? <Body key={app.id} appId={app.id} appName={appName} onClose={onClose} onChanged={onChanged} /> : null}
      </DialogContent>
    </Dialog>
  );
}

function Body({
  appId,
  appName,
  onClose,
  onChanged,
}: {
  appId: string;
  appName: string;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [saved, setSaved] = useState<SignedNames | null>(null);
  const { data: read, isError, refetch } = useQuery({
    queryKey: ["admin", "app-signed-names", appId],
    queryFn: () => adminFetch<{ signed_names: SignedNames }>(path(appId)).then((answer) => answer.signed_names),
    gcTime: 0,
  });
  const change = useMutation({
    mutationFn: (program: string | null) =>
      adminFetch<{ signed_names: SignedNames }>(path(appId), program ? { method: "PUT", body: { program } } : { method: "DELETE" }),
    gcTime: 0, // the answer holds a secret: forget it with the dialog
    onSuccess: ({ signed_names }) => {
      setSaved(signed_names);
      onChanged();
      if (!signed_names.program) {
        toast.success(`${appName} no longer names people`);
        onClose();
      }
    },
  });
  const now = saved ?? read;
  const program = now?.programs.find((row) => row.id === now.program) ?? now?.programs[0];
  const settings = Object.entries(saved?.settings ?? {});
  const busy = change.isPending;

  return (
    <>
      <DialogHeader>
        <DialogTitle>Creations in each person’s Library</DialogTitle>
        <DialogDescription>
          {settings.length
            ? `Copy these into ${program?.label}’s environment settings, then restart it. The secret is shown only now.`
            : now?.program
              ? `On. When ${appName} says who is signed in, what that person makes goes into their own Library.`
              : `Everyone uses ${appName} with one key, so what they make there is in no one’s Library. ${appName} can say who is signed in. What a person makes then goes into their own Library, where they can share or delete it.`}
        </DialogDescription>
      </DialogHeader>
      {settings.length ? (
        <div className="space-y-4">
          {settings.map(([name, value]) => (
            <CopyField key={name} label={name} value={value} />
          ))}
        </div>
      ) : isError ? (
        <p role="alert" className="text-destructive text-sm">
          The setting could not be read.{" "}
          <Button variant="link" className="h-auto p-0" onClick={() => void refetch()}>
            Try again
          </Button>
        </p>
      ) : !now || !program ? (
        <Skeleton className="h-10" />
      ) : (
        <ul className="text-muted-foreground list-disc space-y-1 pl-5 text-sm">
          <li>People are matched by email. Use this only if people can’t change their own email in {appName}.</li>
          <li>Its plan and limits stay the same, and it still keeps no prompts.</li>
          <li>{now.program ? "A new secret stops the one it uses now." : `Needs ${program.needs}.`}</li>
        </ul>
      )}
      {change.isError ? (
        <p role="alert" className="text-destructive text-sm">
          {change.error instanceof Error && change.error.message ? change.error.message : "The change was not saved. Try again."}
        </p>
      ) : null}
      <DialogFooter>
        {settings.length ? (
          <Button onClick={onClose}>Done</Button>
        ) : now?.program && program ? (
          <>
            <Button variant="outline" disabled={busy} onClick={() => change.mutate(program.id)}>
              Make a new secret
            </Button>
            <Button variant="destructive" disabled={busy} onClick={() => change.mutate(null)}>
              Turn off
            </Button>
          </>
        ) : (
          <>
            <Button variant="outline" onClick={onClose}>
              Cancel
            </Button>
            <Button disabled={busy || !program} onClick={() => program && change.mutate(program.id)}>
              Turn on
            </Button>
          </>
        )}
      </DialogFooter>
    </>
  );
}
