"use client";

import { useState } from "react";

const MEDIA_NOUN = { image: "picture", audio: "audio", video: "video" } as const;

/**
 * One generated picture, sound or video, with its own wait and failure
 * (PF-009). Retry loads the same address again.
 */
export function ResultMedia({
  kind,
  url,
  label,
  onRetry,
}: {
  kind: "image" | "audio" | "video";
  url: string;
  label?: string;
  /** Ask for a fresh address first, when the one in hand can expire. */
  onRetry?: () => void;
}) {
  const [state, setState] = useState<"loading" | "ready" | "error">("loading");
  const [attempt, setAttempt] = useState(0);
  const noun = MEDIA_NOUN[kind];
  const events = {
    onError: () => setState("error"),
    ...(kind === "image"
      ? { onLoad: () => setState("ready") }
      : { onLoadedMetadata: () => setState("ready") }),
  };
  if (state === "error")
    return (
      <div role="status" className="flex flex-wrap items-center gap-x-3 rounded-lg border p-3 text-sm">
        The {noun} couldn’t be loaded.
        <button
          type="button"
          className="min-h-11 underline underline-offset-4"
          onClick={() => {
            onRetry?.();
            setAttempt((value) => value + 1);
            setState("loading");
          }}
        >
          Retry
        </button>
      </div>
    );
  return (
    <div className="space-y-1" aria-busy={state === "loading"}>
      {kind === "image" ? (
        // eslint-disable-next-line @next/next/no-img-element
        <img
          key={attempt}
          src={url}
          alt="Generated result"
          className="max-h-96 w-full rounded-lg border object-contain"
          {...events}
        />
      ) : kind === "audio" ? (
        <audio
          key={attempt}
          aria-label={label}
          controls
          src={url}
          className="w-full"
          {...events}
        >
          <a href={url}>Download audio</a>
        </audio>
      ) : (
        <video
          key={attempt}
          aria-label={label}
          controls
          src={url}
          className="max-h-96 w-full rounded-lg"
          {...events}
        />
      )}
      {state === "loading" && (
        <p role="status" className="text-muted-foreground text-sm">
          Loading {noun === "audio" ? "the audio" : `the ${noun}`}…
        </p>
      )}
    </div>
  );
}
