"use client";

import type { ReactNode } from "react";
import { useNow } from "@/components/jobs/job-card";
import { StateWord } from "@/components/product/status-ui";
import type { StateTone } from "@/lib/capability-state";
import { clockWords, type ModeEngine, type RunningMode } from "@/lib/engine-modes";

/** What one kept-off engine is doing, in a word and, where the word is not enough, a line under it. */
export function modeEngineWords(engine: ModeEngine): {
  tone: StateTone;
  word: string;
  note?: string;
} {
  const since = engine.at ? ` since ${clockWords(engine.at)}` : "";
  switch (engine.state) {
    case "finishing":
      return {
        tone: "busy",
        word: engine.work
          ? `Finishing ${engine.work} ${engine.work === 1 ? "request" : "requests"}`
          : "Finishing",
      };
    case "stopping":
      return { tone: "busy", word: "Stopping" };
    case "releasing_memory":
      return { tone: "busy", word: "Giving memory back" };
    case "off":
      return { tone: "off", word: `Off${since}` };
    case "not_managed":
      return {
        tone: "off",
        word: "Gets no new work",
        note: engine.memory === "given_back"
          ? "Azizam cannot stop this engine. It gave its memory back."
          : "Azizam cannot stop this engine, so it may still use memory. Stop it yourself if you need the space.",
      };
    case "still_running":
      return {
        tone: "warn",
        word: "Did not stop",
        note: `It gets no new work, but it is still running.${engine.why ? ` ${engine.why}` : ""}`,
      };
    case "running_again":
      return {
        tone: "warn",
        word: `Running again${since}`,
        note: "Something outside Azizam started it. It still gets no new work.",
      };
    case "already_off":
      return { tone: "off", word: "Was already off" };
    case "missing":
      return { tone: "unknown", word: "No longer set up" };
    default:
      return { tone: "unknown", word: "Unknown" };
  }
}

/** The running mode: what is out of use, why, since when, and what each engine is doing now. */
export function RunningModePanel({
  running,
  engineName,
  actions,
}: {
  running: RunningMode;
  engineName: (id: string) => string;
  actions?: ReactNode;
}) {
  const now = useNow(running.ends_at !== null);
  const overdue = running.ends_at !== null && running.ends_at <= now;
  return (
    <section
      aria-labelledby="running-mode-heading"
      className="bg-card rounded-panel min-w-0 border p-4"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 basis-64">
          <h2 id="running-mode-heading" className="text-body font-semibold break-words">
            {running.name} is on
          </h2>
          <p className="text-meta text-muted-foreground">
            Since {clockWords(running.started_at)}
            {running.ends_at !== null && !overdue
              ? running.switch_back
                ? `. Goes back to normal by itself at ${clockWords(running.ends_at)}.`
                : `, planned until ${clockWords(running.ends_at)}`
              : null}
          </p>
        </div>
        {actions ? <div className="flex flex-wrap items-center gap-2">{actions}</div> : null}
      </div>
      {overdue && running.ends_at !== null ? (
        <p className="text-warning text-meta mt-3 font-medium">
          {running.switch_back
            ? now - running.ends_at < 60
              ? "The end time has come. Going back to normal."
              : `The mode is still on after its end time of ${clockWords(running.ends_at)}. The owner can choose Back to normal on the Engines page to end it now.`
            : `You planned to end this at ${clockWords(running.ends_at)}. It stays on until you go back to normal.`}
        </p>
      ) : null}
      <ul aria-label="Engines kept off" className="mt-3 divide-y border-t">
        {running.engines.map((engine) => {
          const { tone, word, note } = modeEngineWords(engine);
          return (
            <li key={engine.id} className="py-2.5">
              <div className="flex min-w-0 items-center justify-between gap-3">
                <span className="text-body min-w-0 font-medium break-words">{engineName(engine.id)}</span>
                <span className="shrink-0"><StateWord tone={tone} word={word} /></span>
              </div>
              {note ? <p className="text-meta text-muted-foreground mt-0.5">{note}</p> : null}
            </li>
          );
        })}
      </ul>
      <p className="text-meta text-muted-foreground border-t pt-3">
        People and apps that ask for one of these read: “{running.sentence}”
      </p>
    </section>
  );
}
