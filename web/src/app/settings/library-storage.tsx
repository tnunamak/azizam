"use client";

import { Fragment, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2 } from "lucide-react";
import { useViewer } from "@/components/shell/session";
import { SettingRow, SettingsSection } from "@/components/product/setting-row";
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
import { Progress } from "@/components/ui/progress";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { adminFetch } from "@/lib/api";
import {
  CONNECT_DESCRIPTION,
  CONNECT_HELPER,
  DISCONNECT_QUESTION,
  EMPTY_FORM,
  KEEP_EVERYTHING,
  LIBRARY_STORAGE_PATH,
  connectBody,
  copyProgressPercent,
  filesAndSize,
  formFromStorage,
  formReady,
  hasWorkLeft,
  keepHereChoices,
  keepHereLabel,
  onlyThereSentence,
  pollIntervalMs,
  refusalSentence,
  sinceSentence,
  storageHeadline,
  tooLargeSentence,
  unreadableSentence,
  type LibraryStorageForm,
  type LibraryStorageView,
} from "@/lib/library-storage";
import { toast } from "@/lib/toast";
import { SectionLoadFailed } from "./load-failed";

const libraryStorageKey = ["settings", "library-storage"] as const;

/**
 * Where the Library's files are kept (docs/design/LIBRARY_STORAGE.md
 * section 7): this computer, and the owner's own S3-compatible storage when
 * they connect one. Owner only; a member does not see the section at all.
 * adminFetch carries the session's CSRF header on writes and opens the
 * step-up prompt on a 401 reauth_required, retrying once, the same as the
 * other owner settings.
 */
export function LibraryStorageSection() {
  const owner = useViewer().role === "owner";
  const queryClient = useQueryClient();
  const { data, isPending, isError, error, refetch, isRefetching } = useQuery({
    queryKey: libraryStorageKey,
    meta: { page: "settings" },
    enabled: owner,
    retry: false,
    queryFn: () =>
      adminFetch<LibraryStorageView>(LIBRARY_STORAGE_PATH),
    // Every 5 seconds while files are still copying, else every minute.
    // refetchIntervalInBackground false (the query client's default too)
    // keeps it to while the page is visible.
    refetchInterval: (query) => pollIntervalMs(query.state.data),
    refetchIntervalInBackground: false,
  });
  const [formOpen, setFormOpen] = useState(false);
  const [form, setForm] = useState<LibraryStorageForm>(EMPTY_FORM);
  const [formError, setFormError] = useState<string | null>(null);
  // The setting as the person saw it when they opened a dialog. The list goes on refreshing behind it.
  const [revision, setRevision] = useState("");
  const [disconnectOpen, setDisconnectOpen] = useState(false);
  const [disconnectError, setDisconnectError] = useState<string | null>(null);
  const [announcement, setAnnouncement] = useState("");

  const connect = useMutation({
    mutationFn: (body: ReturnType<typeof connectBody>) =>
      adminFetch<LibraryStorageView>(LIBRARY_STORAGE_PATH, {
        method: "PUT",
        body,
        headers: { "If-Match": revision },
      }),
    onSuccess: (view) => {
      // The keys are never kept: the form, keys included, goes away.
      setForm(EMPTY_FORM);
      setFormError(null);
      setFormOpen(false);
      queryClient.setQueryData(libraryStorageKey, view);
      setAnnouncement("Storage connected.");
      toast.success("Storage connected.");
    },
    onError: (mutationError) => {
      // A refusal keeps what the person typed, keys included, so they can
      // fix one field and try again.
      setFormError(refusalSentence(mutationError));
    },
  });

  const disconnect = useMutation({
    mutationFn: () =>
      adminFetch<LibraryStorageView>(LIBRARY_STORAGE_PATH, {
        method: "DELETE",
        headers: { "If-Match": revision },
      }),
    onSuccess: (view) => {
      setDisconnectError(null);
      queryClient.setQueryData(libraryStorageKey, view);
      setAnnouncement("Storage disconnected.");
      toast.success("Storage disconnected.");
    },
    onError: (mutationError) => {
      setDisconnectError(refusalSentence(mutationError));
    },
  });

  const keepHere = useMutation({
    mutationFn: (choice: string) =>
      adminFetch<LibraryStorageView>(LIBRARY_STORAGE_PATH, {
        method: "PATCH",
        body: {
          keep_here_gb: choice === KEEP_EVERYTHING ? null : Number(choice),
        },
        headers: { "If-Match": data?.revision ?? "" },
      }),
    onSuccess: (view) => {
      queryClient.setQueryData(libraryStorageKey, view);
      setAnnouncement("Saved.");
      toast.success("Saved.");
    },
  });

  if (!owner) return null;

  const storage = data?.storage ?? null;
  const onlyThere = storage ? onlyThereSentence(storage) : null;
  const tooLarge = storage ? tooLargeSentence(storage.too_large) : null;
  const unreadable = storage ? unreadableSentence(storage.unreadable) : null;
  const since =
    storage && storage.state !== "ok" ? sinceSentence(storage.since) : null;

  function openForm() {
    setForm(storage ? formFromStorage(storage) : EMPTY_FORM);
    setFormError(null);
    setRevision(data?.revision ?? "");
    setFormOpen(true);
  }

  return (
    <>
    <SettingsSection id="library-storage" title="Where files are kept">
      {isPending ? (
        <p role="status" className="text-muted-foreground text-meta p-4">
          Loading where files are kept…
        </p>
      ) : isError ? (
        <SectionLoadFailed
          thing="where files are kept"
          error={error}
          onRetry={() => void refetch()}
          retrying={isRefetching}
        />
      ) : (
        <>
          <SettingRow
            label="This computer"
            wrapDescription
            description={
              <>
                <span className="block">{filesAndSize(data.here)}</span>
                <span className="block [overflow-wrap:anywhere]">
                  {data.here.path.split("/").map((part, at) => (
                    <Fragment key={at}>
                      {at ? "/" : null}
                      {/* A long path breaks between its folders. */}
                      {at ? <wbr /> : null}
                      {part}
                    </Fragment>
                  ))}
                </span>
                {storage && storage.keep_here_gb !== null ? (
                  <span className="block">
                    Keeps the files you used last. The others open from your
                    storage.
                  </span>
                ) : null}
                {keepHere.isError ? (
                  <span role="alert" className="text-destructive block">
                    {refusalSentence(keepHere.error)}
                  </span>
                ) : null}
              </>
            }
            control={
              storage ? (
                <Select
                  value={String(storage.keep_here_gb ?? KEEP_EVERYTHING)}
                  disabled={keepHere.isPending}
                  onValueChange={(choice) => keepHere.mutate(choice)}
                >
                  <SelectTrigger
                    size="sm"
                    aria-label="Keep on this computer"
                    className="sm:min-w-32"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {keepHereChoices(storage.keep_here_gb).map((choice) => (
                      <SelectItem key={choice} value={choice}>
                        {keepHereLabel(choice)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              ) : undefined
            }
          />
          {storage ? (
            <>
              <SettingRow
                label="Your own storage"
                wrapDescription
                controlClassName="flex-wrap justify-end"
                description={
                  <>
                    <span className="block">{storageHeadline(storage)}</span>
                    <span className="block [overflow-wrap:anywhere]">
                      {storage.address} · {storage.bucket}
                      {storage.folder ? ` · ${storage.folder}` : ""}
                    </span>
                    {storage.state !== "ok" ? (
                      <span className="block">
                        {since ? `${since}. ` : ""}New files are safe on this
                        computer.
                      </span>
                    ) : null}
                    {storage.state !== "ok" && hasWorkLeft(storage) ? (
                      <span className="block">
                        {`${filesAndSize(storage.to_copy)} still to copy.`}
                      </span>
                    ) : null}
                    {onlyThere ? (
                      <span id="library-storage-only-there" className="block">
                        {onlyThere}
                      </span>
                    ) : null}
                    {tooLarge ? (
                      <span className="block">{tooLarge}</span>
                    ) : null}
                    {unreadable ? (
                      <span className="block">{unreadable}</span>
                    ) : null}
                  </>
                }
                control={
                  <>
                    <Button size="sm" variant="outline" onClick={openForm}>
                      Change keys
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={!!onlyThere || disconnect.isPending}
                      aria-describedby={
                        onlyThere ? "library-storage-only-there" : undefined
                      }
                      onClick={() => {
                        setDisconnectError(null);
                        setRevision(data.revision);
                        setDisconnectOpen(true);
                      }}
                    >
                      Disconnect
                    </Button>
                  </>
                }
              />
              {hasWorkLeft(storage) ? (
                <div className="px-4 py-2.5">
                  <Progress
                    value={copyProgressPercent(storage)}
                    aria-label="Copying files to your storage"
                  />
                </div>
              ) : null}
            </>
          ) : (
            <SettingRow
              label="Your own storage"
              wrapDescription
              description={CONNECT_DESCRIPTION}
              control={
                <Button size="sm" onClick={openForm}>
                  Connect
                </Button>
              }
            />
          )}
        </>
      )}
    </SettingsSection>

      {/* One live region for the result of connecting or disconnecting. */}
      <p aria-live="polite" className="sr-only">
        {announcement}
      </p>

      <Dialog
        open={formOpen}
        onOpenChange={(open) => {
          if (connect.isPending) return;
          if (!open)
            setForm((current) => ({
              ...current,
              accessKey: "",
              secretKey: "",
            }));
          setFormOpen(open);
        }}
      >
        <DialogContent
          className="max-h-[85dvh] overflow-y-auto sm:max-w-md"
          onEscapeKeyDown={(event) => {
            if (connect.isPending) event.preventDefault();
          }}
          onPointerDownOutside={(event) => {
            if (connect.isPending) event.preventDefault();
          }}
          onInteractOutside={(event) => {
            if (connect.isPending) event.preventDefault();
          }}
        >
          <DialogHeader>
            <DialogTitle>
              {storage ? "Change keys" : "Connect your storage"}
            </DialogTitle>
            <DialogDescription>{CONNECT_HELPER}</DialogDescription>
          </DialogHeader>
          <form
            noValidate
            className="space-y-4"
            onSubmit={(event) => {
              event.preventDefault();
              if (formReady(form) && !connect.isPending)
                connect.mutate(connectBody(form));
            }}
          >
            <Field label="Address" required>
              <Input
                type="url"
                autoComplete="off"
                placeholder="https://s3.example.com"
                value={form.address}
                disabled={connect.isPending}
                onChange={(event) =>
                  setForm({ ...form, address: event.target.value })
                }
              />
            </Field>
            <Field label="Bucket" required>
              <Input
                autoComplete="off"
                value={form.bucket}
                disabled={connect.isPending}
                onChange={(event) =>
                  setForm({ ...form, bucket: event.target.value })
                }
              />
            </Field>
            <Field label="Folder (optional)">
              <Input
                autoComplete="off"
                value={form.folder}
                disabled={connect.isPending}
                onChange={(event) =>
                  setForm({ ...form, folder: event.target.value })
                }
              />
            </Field>
            <Field
              label="Region (optional)"
              help="Leave empty unless your storage asks for one"
            >
              <Input
                autoComplete="off"
                value={form.region}
                disabled={connect.isPending}
                onChange={(event) =>
                  setForm({ ...form, region: event.target.value })
                }
              />
            </Field>
            <Field label="Access key" required>
              <Input
                autoComplete="off"
                value={form.accessKey}
                disabled={connect.isPending}
                onChange={(event) =>
                  setForm({ ...form, accessKey: event.target.value })
                }
              />
            </Field>
            <Field label="Secret key" required>
              <Input
                type="password"
                autoComplete="off"
                value={form.secretKey}
                disabled={connect.isPending}
                onChange={(event) =>
                  setForm({ ...form, secretKey: event.target.value })
                }
              />
            </Field>
            {formError ? (
              <p role="alert" className="text-destructive text-meta">
                {formError}
              </p>
            ) : null}
            <DialogFooter>
              <Button
                type="button"
                variant="ghost"
                disabled={connect.isPending}
                onClick={() => {
                  setForm((current) => ({
                    ...current,
                    accessKey: "",
                    secretKey: "",
                  }));
                  setFormOpen(false);
                }}
              >
                Cancel
              </Button>
              <Button
                type="submit"
                aria-busy={connect.isPending || undefined}
                disabled={!formReady(form) || connect.isPending}
              >
                {connect.isPending ? (
                  <Loader2 className="animate-spin" aria-hidden />
                ) : null}
                {connect.isPending ? "Testing…" : "Test and connect"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <ConfirmDialog
        open={disconnectOpen}
        onOpenChange={setDisconnectOpen}
        title="Disconnect this storage?"
        description={
          <>
            <span className="block">{DISCONNECT_QUESTION}</span>
            {disconnectError ? (
              <span role="alert" className="text-destructive mt-2 block">
                {disconnectError}
              </span>
            ) : null}
          </>
        }
        confirmLabel="Disconnect"
        danger={false}
        onConfirm={async () => {
          await disconnect.mutateAsync();
        }}
      />
    </>
  );
}
