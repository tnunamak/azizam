"use client";

import Link from "next/link";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, Loader2 } from "lucide-react";
import { MediaInput } from "@/components/media-input/media-input";
import { useFileJob, type FileJob } from "@/components/jobs/use-file-job";
import { ErrorState } from "@/components/product";
import { Button } from "@/components/ui/button";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import {
  MAX_JOB_FILE_BYTES,
  cancelJob,
  fileWords,
  jobAction,
  jobChoice,
  jobModelName,
  jobRunning,
  runOnFiles,
  type JobFile,
  type JobOffer,
} from "@/lib/file-jobs";
import { kindFromMediaType } from "@/lib/media-kind";
import { networkFetch } from "@/lib/network-error";
import { meshElapsed } from "./mesh-mode";
import { ResultMedia } from "./result-media";

type PanelProps = {
  personId: string;
  /** The Try key's secret, prepared on first use. Null when Try could not prepare one. */
  getSecret: () => Promise<string | null>;
};

/** A labelled pick-list, as the other Try forms draw one. */
function Choice({ label, value, options, onChange }: {
  label: string;
  value: string;
  options: { id: string; label: string }[];
  onChange: (value: string) => void;
}) {
  const id = useId();
  return (
    <div className="space-y-2">
      <span id={id} className="block text-sm font-medium">{label}</span>
      <Select value={value} onValueChange={(next) => next && onChange(next)}>
        <SelectTrigger aria-labelledby={id} className="w-full min-w-0 overflow-hidden [&_[data-slot=select-value]]:min-w-0">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {options.map((option) => (
            <SelectItem key={option.id} value={option.id}>{option.label}</SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}

/** One input's kind for the picker, when it takes one kind of file; any other input takes a file of its types. */
function pickerTypes(accepts: string[]) {
  const types = accepts.includes("*/*") ? undefined : accepts;
  const kinds = new Set((types ?? []).map((type) => kindFromMediaType(type)));
  return { types, kind: kinds.size === 1 ? [...kinds][0] : null };
}

/**
 * The jobs engines declare, each with one form: its files, its choice of model, and the named files it makes. The
 * form is drawn from the offer alone, so a new kind of job needs no code here.
 */
export function JobsMode({ offers, ...props }: PanelProps & { offers: JobOffer[] }) {
  const [picked, setPicked] = useState("");
  const offer = offers.find((item) => item.id === picked) ?? offers[0];
  if (!offer) return null;
  return (
    <JobPanel
      key={offer.id}
      offer={offer}
      choice={offers.length > 1 ? (
        <Choice
          label="What to do"
          value={offer.id}
          options={offers.map((item) => ({ id: item.id, label: item.label }))}
          onChange={setPicked}
        />
      ) : null}
      {...props}
    />
  );
}

function JobPanel({ offer, choice, personId, getSecret }: PanelProps & { offer: JobOffer; choice: React.ReactNode }) {
  const [files, setFiles] = useState<Record<string, JobFile>>({});
  const [picked, setPicked] = useState("");
  const [sending, setSending] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const fieldId = useId();
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const queryClient = useQueryClient();
  const { started, job, running, unreachable, temporaryReason, follow } = useFileJob(personId, `try:${offer.id}`);
  const model = offer.models.some((item) => item.id === picked) ? picked : (offer.models[0]?.id ?? "");
  const working = sending || running;

  useEffect(() => {
    if (!running) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [running]);

  async function run(event: FormEvent) {
    event.preventDefault();
    const missing = offer.files.find((file) => file.required && !files[file.name]);
    if (missing) {
      setError(`Choose a file for ${fileWords(missing.name)} first.`);
      return;
    }
    setError(null);
    setSending(true);
    follow(null);
    try {
      const secret = await getSecret();
      // Try says why above the tabs when it could not prepare a key.
      if (secret) follow({ jobId: await runOnFiles(secret, offer, model, files), offerId: offer.id });
    } catch (failure) {
      if (mounted.current) setError(failure instanceof Error ? failure.message : "Couldn’t start this. Try again.");
    } finally {
      if (mounted.current) setSending(false);
    }
  }

  async function cancel() {
    if (!started) return;
    setCancelling(true);
    setError(null);
    try {
      await cancelJob(started.jobId);
      await queryClient.invalidateQueries({ queryKey: ["person-job", personId, started.jobId] });
    } catch (failure) {
      if (mounted.current) setError(failure instanceof Error ? failure.message : "Couldn’t cancel this. Try again.");
    } finally {
      if (mounted.current) setCancelling(false);
    }
  }

  const failed = job?.status === "failed" ? job.error?.trim() || "This couldn’t finish. Try again." : null;
  return (
    <div className="grid gap-5 lg:grid-cols-[minmax(0,0.9fr)_minmax(0,1.1fr)]">
      <form noValidate onSubmit={(event) => void run(event)} className="bg-card min-w-0 space-y-4 rounded-xl border p-5">
        {offer.words.help && <p className="text-muted-foreground text-sm">{offer.words.help}</p>}
        {choice}
        {offer.files.map((input) => {
          const { types, kind } = pickerTypes(input.accepts);
          const label = fileWords(input.name) + (input.required ? "" : " (optional)");
          const id = `${fieldId}-${input.name}`;
          return (
            <div key={input.name} role="group" aria-labelledby={`${id}-label`} className="space-y-2">
              <span id={`${id}-label`} className="block text-sm font-medium">{label}</span>
              <MediaInput
                id={id}
                label={label}
                kind={kind}
                types={types}
                hint=""
                maxBytes={MAX_JOB_FILE_BYTES}
                required={input.required}
                file={files[input.name]?.file ?? null}
                onFileChange={(file, assetId) => setFiles((current) => {
                  const next = { ...current };
                  if (file) next[input.name] = { file, assetId };
                  else delete next[input.name];
                  return next;
                })}
              />
            </div>
          );
        })}
        {offer.models.length > 1 && (
          <Choice
            label={jobChoice(offer)}
            value={model}
            options={offer.models.map((item) => ({ id: item.id, label: jobModelName(item) }))}
            onChange={setPicked}
          />
        )}
        {error && <p role="alert" className="text-destructive text-sm">{error}</p>}
        <Button type="submit" className="min-h-11" disabled={working} aria-busy={sending || undefined}>
          {jobAction(offer)}
        </Button>
        {working && (
          <div role="status" className="flex flex-wrap items-center gap-3 text-sm">
            <Loader2 className="size-4 animate-spin" aria-hidden="true" />
            <span>{sending ? "Sending your file…" : cancelling || job?.cancel_requested ? "Canceling…" : jobRunning(offer)}</span>
            {running && started && (
              <span className="text-muted-foreground tabular-nums">Elapsed {meshElapsed(now - started.startedAt)}</span>
            )}
            {unreachable && <span className="text-muted-foreground">Reconnecting…</span>}
            {running && temporaryReason && <span className="text-muted-foreground">{temporaryReason}</span>}
            {running && (
              <Button type="button" variant="outline" className="min-h-11" disabled={cancelling} onClick={() => void cancel()}>
                Cancel
              </Button>
            )}
          </div>
        )}
        {running && (
          <p className="text-muted-foreground text-sm">You can leave this page. The result will be in your Library.</p>
        )}
      </form>
      <section
        aria-label={`${offer.label} result`}
        className="bg-card min-w-0 space-y-5 rounded-xl border p-5"
        // One part plays at a time.
        onPlayCapture={(event) => {
          for (const player of event.currentTarget.querySelectorAll<HTMLMediaElement>("audio, video"))
            if (player !== event.target) player.pause();
        }}
      >
        {job?.status === "succeeded" ? (
          <>
            {job.assets.map((asset, index) => (
              <NamedResult key={asset.asset_id} asset={asset} name={asset.name ? fileWords(asset.name) : `Result ${index + 1}`} />
            ))}
            <p className="text-muted-foreground text-sm">
              Saved in your{" "}
              <Link prefetch={false} href="/library/" className="text-foreground underline underline-offset-4">Library</Link>.
            </p>
          </>
        ) : failed ? (
          <p role="alert" className="text-destructive text-sm">{failed}</p>
        ) : (
          <p className="text-muted-foreground text-sm">{job?.status === "canceled" ? "Canceled." : "Your result appears here."}</p>
        )}
      </section>
    </div>
  );
}

type LibraryRow = { asset: { kind?: string; media_type?: string; file_name?: string | null; download_url?: string | null } };

/** One file a job made: its name, a player when it is a picture, sound or video, and a download. */
function NamedResult({ asset, name }: { asset: FileJob["assets"][number]; name: string }) {
  const labelId = useId();
  const { data, isError, refetch } = useQuery({
    queryKey: ["try", "job-result", asset.asset_id],
    queryFn: async ({ signal }) => {
      const response = await networkFetch(`/me/api/media/${encodeURIComponent(asset.asset_id)}`, {
        credentials: "same-origin",
        cache: "no-store",
        signal,
      });
      if (!response.ok) throw new Error("unavailable");
      return ((await response.json()) as LibraryRow).asset;
    },
    retry: false,
    refetchOnWindowFocus: false,
  });
  const url = data?.download_url;
  const kind = data?.kind ?? kindFromMediaType(data?.media_type ?? asset.media_type);
  return (
    <div role="group" aria-labelledby={labelId} className="space-y-2">
      <div className="flex min-h-8 items-center justify-between gap-3">
        <h3 id={labelId} className="min-w-0 text-sm font-medium break-words">{name}</h3>
        {url && (
          <Button asChild variant="outline" size="sm" className="max-sm:h-11">
            <a href={url} download={data?.file_name || name} aria-label={`Download ${name}`}>
              <Download aria-hidden="true" />
              Download
            </a>
          </Button>
        )}
      </div>
      {isError ? (
        <ErrorState thing={name} onRetry={() => void refetch()} />
      ) : url && (kind === "image" || kind === "audio" || kind === "video") ? (
        <ResultMedia kind={kind} url={url} label={name} onRetry={() => void refetch()} />
      ) : !url ? (
        <p role="status" className="text-muted-foreground text-sm">Loading…</p>
      ) : null}
    </div>
  );
}
