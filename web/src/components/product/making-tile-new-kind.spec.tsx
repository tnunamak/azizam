import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { LongJob } from "@/components/jobs/job-notices";
import { jobView } from "@/components/jobs/job-view";
import { MakingTile } from "./making-tile";

describe("making tiles for a new capability kind", () => {
  it("renders diagram with the File glyph and a visible generic phrase", () => {
    const html = renderToStaticMarkup(createElement(MakingTile, { kind: "diagram" }));
    expect(html).toContain("lucide-file");
    expect(html).toContain("Making your creation");
    expect(html).not.toContain("undefined");
  });

  it("keeps the established image, video and audio glyphs and copy", () => {
    for (const [kind, glyph, copy] of [
      ["image", "lucide-image", "Making your picture"],
      ["video", "lucide-video", "Making your video"],
      ["audio", "lucide-audio-lines", "Making your audio"],
    ]) {
      const html = renderToStaticMarkup(createElement(MakingTile, { kind }));
      expect(html).toContain(glyph);
      expect(html).toContain(copy);
    }
  });

  it("keeps an unknown kind's warning and extra classes visible", () => {
    const html = renderToStaticMarkup(createElement(MakingTile, {
      kind: "diagram", risk: "Diagrams are off right now, so this may not finish.", className: "custom-tile",
    }));
    expect(html).toContain("custom-tile");
    expect(html).toContain("Making your creation");
    expect(html).toContain("Diagrams are off right now, so this may not finish.");
  });

  it("opens the work it stands for, and is plain words without a page to open", () => {
    const html = renderToStaticMarkup(createElement(MakingTile, { kind: "video", href: "/library/?job=mj_1" }));
    expect(html).toMatch(/<a [^>]*href="\/library\?job=mj_1"[^>]*>Making your video<\/a>/);
    expect(renderToStaticMarkup(createElement(MakingTile, { kind: "video" }))).not.toContain("<a ");
  });

  it("says that work waits its turn, and counts only from the real start", () => {
    const now = Math.floor(Date.now() / 1000);
    const tile = (over: Partial<LongJob>) => renderToStaticMarkup(createElement(MakingTile, {
      kind: "audio", noun: "song", askedAt: now - 600,
      view: jobView({ job_id: "mj_1", intent: "audio.generate", status: "running", created_at: 1, updated_at: 1, assets: [], ...over }),
    }));
    const waiting = tile({ phase: "waiting", queue_position: 2 });
    expect(waiting).toContain("Your song: </span>Waiting its turn");
    expect(waiting).toContain("2 ahead of you");
    expect(waiting).not.toContain("animate-pulse");
    expect(tile({ phase: "making", making_started_at: now - 40 })).toMatch(/Making your song.*4\d s so far/);
    // "Stopping your song" says it all: the line under it does not repeat it.
    const stopping = tile({ phase: "making", making_started_at: now - 40, cancel_requested: true });
    expect(stopping.match(/Stopping/g)).toHaveLength(1);
    expect(stopping).toContain("Asked for ");
    // The start is not known, so only the time it was asked for is told.
    expect(tile({ phase: "making" })).toContain("Asked for ");
  });

  it("does not treat inherited object keys as supported drawing kinds", () => {
    for (const kind of ["constructor", "toString", "__proto__"]) {
      const html = renderToStaticMarkup(createElement(MakingTile, { kind }));
      expect(html).toContain("lucide-file");
      expect(html).toContain("Making your creation");
    }
  });
});
