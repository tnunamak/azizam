"use client";

import Link from "next/link";
import { AudioLines, File, ImageIcon, Video } from "lucide-react";
import { cn } from "@/lib/cn";
import { RelativeTime } from "@/components/product/relative-time";
import { type JobView, madeNoun, placeWords, tileWords } from "@/components/jobs/job-view";
import { useNow } from "@/components/jobs/job-card";

export type MakingKind = string;

const ICONS: Readonly<Record<string, typeof ImageIcon>> = { image: ImageIcon, video: Video, audio: AudioLines };

/**
 * Work the gateway accepted and has not finished: calm. `href` opens it. The
 * words stay visible at every width, because a bare icon on a phone does not
 * say what is happening or that it may not finish. `risk` is the one warning
 * the viewer needs; the time is secondary and may be dropped on a phone.
 */
export function MakingTile({
  kind,
  noun = madeNoun(kind),
  view,
  askedAt,
  risk,
  href,
  className,
}: {
  kind: MakingKind;
  /** What it makes, when its job says more than its kind: "song". */
  noun?: string;
  /** How its job is doing. Without it, nobody knows whether its turn has come. */
  view?: JobView | null;
  /** Epoch seconds. When it was asked for, which is not when the making began. */
  askedAt?: number | null;
  risk?: string | null;
  /** The page that shows its words, its time and Cancel. */
  href?: string | null;
  className?: string;
}) {
  const knownKind = Object.prototype.hasOwnProperty.call(ICONS, kind);
  const Icon = (knownKind ? ICONS[kind] : undefined) ?? File;
  const now = useNow(view?.makingSince != null);
  const waiting = view?.state === "waiting" && !view.stopping;
  const { title, line } = tileWords(view ?? null, noun, now);
  const words = view?.stopping ? `Stopping your ${noun}` : waiting ? <><span className="sr-only">Your {noun}: </span>Waiting its turn</> : title;
  const detail = waiting ? placeWords(view.ahead) : view?.makingSince != null && !view.stopping ? line : null;
  return (
    <div
      className={cn(
        "group relative bg-muted text-muted-foreground rounded-media flex aspect-square min-w-0 flex-col items-center justify-center gap-1 overflow-hidden p-2 text-center sm:gap-2 sm:p-3",
        className,
      )}
    >
      <Icon
        aria-hidden="true"
        className={cn(
          "size-5 shrink-0",
          !waiting && "motion-safe:animate-pulse",
          // A phone tile is about 86 px wide: with a warning the words need the room.
          risk && "max-sm:hidden",
        )}
      />
      <p className="text-foreground text-badge sm:text-meta font-medium">
        {href ? (
          <Link prefetch={false} href={href} className="group-hover:underline after:absolute after:inset-0">{words}</Link>
        ) : words}
      </p>
      {detail ? (
        <p className="text-badge font-normal max-sm:sr-only">{detail}</p>
      ) : askedAt != null ? (
        <p className="text-badge font-normal max-sm:sr-only">
          Asked for <RelativeTime ts={askedAt} fallback="" />
        </p>
      ) : null}
      {risk ? (
        <p className="text-warning text-badge">
          <span className="sm:hidden">May not finish</span>
          <span className="max-sm:sr-only">{risk}</span>
        </p>
      ) : null}
    </div>
  );
}
