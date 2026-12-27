import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { focusManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ViewerContext } from "@/components/shell/session";
import { keptWorkLines, unsavedWorkNow } from "@/lib/unsaved-work";
import { JobCard } from "./job-card";
import type { LongJob } from "./job-notices";

const START = 1_800_000_000;
const first: LongJob = {
  job_id: "mj_1", intent: "video.generate", status: "queued", created_at: START, updated_at: START, assets: [],
};
let answer: Partial<LongJob> = {};
let status = 200;
let refusal: unknown = {};
const asked = vi.fn();
const clients: QueryClient[] = [];

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(START * 1000);
  answer = {};
  status = 200;
  refusal = {};
  asked.mockReset();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    asked(url);
    return Response.json(status === 200 ? { job: { ...first, ...answer } } : refusal, { status });
  }));
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  focusManager.setFocused(undefined);
  vi.useRealTimers();
});

const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
/** Until the next look has been asked, answered and drawn: the answer is drawn a timer later than it arrives. */
const look = async (ms: number) => {
  await pass(ms);
  await pass(10);
};

async function show(props: Partial<React.ComponentProps<typeof JobCard>> = {}, signedIn = true) {
  const client = new QueryClient();
  clients.push(client);
  const onEnded = vi.fn();
  const onTryAgain = vi.fn();
  const onEdit = vi.fn();
  const viewer = signedIn
    ? { authenticated: true, id: "alice", name: "Alice", email: null, role: "member" as const, admin: false }
    : { authenticated: false, name: "", email: null, role: "member" as const, admin: false };
  const view = render(
    <QueryClientProvider client={client}>
      <ViewerContext.Provider value={viewer}>
        <section aria-live="polite">
          <JobCard job={first} noun="video" onEnded={onEnded} onTryAgain={onTryAgain} onEdit={onEdit} {...props} />
        </section>
      </ViewerContext.Provider>
    </QueryClientProvider>,
  );
  await look(0);
  return { onEnded, onTryAgain, onEdit, view };
}

test("it asks by itself: after 5 s, then less often up to 30 s, and at once after a change", async () => {
  await show();
  expect(asked).toHaveBeenCalledTimes(1);
  expect(asked).toHaveBeenCalledWith("/me/api/jobs/mj_1");
  const waits: number[] = [];
  for (let count = 2; count <= 6; count += 1) {
    let waited = 0;
    while (asked.mock.calls.length < count && waited < 60_000) {
      await pass(1_000);
      waited += 1_000;
    }
    waits.push(waited / 1000);
  }
  expect(waits).toEqual([5, 10, 20, 30, 30]);
  answer = { status: "running", phase: "making" };
  await pass(30_000);
  const before = asked.mock.calls.length;
  await pass(5_000);
  expect(asked).toHaveBeenCalledTimes(before + 1);
});

test("a hidden page asks nothing, and a page shown again asks at once", async () => {
  await show();
  act(() => focusManager.setFocused(false));
  await pass(120_000);
  expect(asked).toHaveBeenCalledTimes(1);
  await act(async () => focusManager.setFocused(true));
  await pass(0);
  expect(asked).toHaveBeenCalledTimes(2);
});

test("it says the place, then the time, and that the person can leave", async () => {
  answer = { queue_position: 2 };
  await show({ typicalSeconds: 120 });
  expect(screen.getByText("Waiting its turn. 2 ahead of you.")).toBeVisible();
  expect(screen.getByText("You can close this. The result will be in your Library.")).toBeVisible();
  answer = { status: "running", phase: "making", making_started_at: START - 35 };
  await look(5_000);
  const words = screen.getByText(/^Making your video\./);
  expect(words).toHaveTextContent("Making your video. Usually about 2 min; 40 s so far.");
  await pass(1_000);
  expect(words).toHaveTextContent("41 s so far.");
  // The section reads changes out, so the ticking part must not be one.
  expect(screen.getByText(/so far/)).toHaveAttribute("aria-live", "off");
  expect(screen.getByText(/so far/)).not.toHaveTextContent("Making");
  expect(screen.getByText("You can close this. The result will be in your Library.")).toBeVisible();
});

test("a time that is not known is left out", async () => {
  answer = { status: "running", phase: "making" };
  await show();
  expect(screen.getByText("Making your video.")).toBeVisible();
});

test("an end is told once and nothing is asked after it", async () => {
  answer = { status: "succeeded" };
  const { onEnded } = await show();
  expect(onEnded).toHaveBeenCalledTimes(1);
  expect(onEnded).toHaveBeenCalledWith(expect.objectContaining({ job_id: "mj_1", status: "succeeded" }), true);
  await pass(120_000);
  await act(async () => focusManager.setFocused(false));
  await act(async () => focusManager.setFocused(true));
  await pass(0);
  expect(asked).toHaveBeenCalledTimes(1);
  expect(onEnded).toHaveBeenCalledTimes(1);
});

test("a request to stop does not promise that the result will be discarded", async () => {
  answer = { status: "running", cancel_requested: true };
  await show();
  expect(screen.getByText("Stopping your video.")).toBeVisible();
  expect(screen.queryByText(/Nothing of it will be kept/)).not.toBeInTheDocument();
  answer = { status: "completed", cancel_requested: false };
  await look(5_000);
  expect(screen.getByText("Your video is ready. Loading it here.")).toBeVisible();
});

test("a failure gives its reason and Try again", async () => {
  answer = { status: "failed", error: "The photo is too small.", retryable: true };
  const { onEnded, onTryAgain } = await show();
  expect(screen.getByRole("heading", { name: "We couldn’t make this" })).toBeVisible();
  expect(screen.getByText("The photo is too small.")).toBeVisible();
  expect(onEnded).toHaveBeenCalledWith(expect.anything(), false);
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(onTryAgain).toHaveBeenCalledTimes(1);
});

test("a request that was refused for what it asks goes back to the form", async () => {
  answer = { status: "failed", error: "This workflow does not make videos that long.", error_category: "invalid_input" };
  const { onEdit } = await show();
  expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Edit and run again" }));
  expect(onEdit).toHaveBeenCalledTimes(1);
});

test.each([
  { error: "media job executor error: The run stopped." },
  { error: "We couldn’t tell where this request stopped. Try again.", error_details: { layer: "unknown" } },
])("a failure without a sentence for people says that nobody knows (%o)", async (failure) => {
  answer = { status: "failed", retryable: true, ...failure };
  await show();
  expect(screen.getByText("Something went wrong and we don’t know what. Your words are still here. Try again.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
});

test("work that goes on past ten minutes says so, unless that is usual for it", async () => {
  const long = /^This is taking much longer than usual\. It is still being made/;
  answer = { status: "running", phase: "making", making_started_at: START - 700, typical_seconds: 600 };
  await show();
  expect(screen.queryByText(long)).toBeNull();
  answer = { ...answer, typical_seconds: 120 };
  await look(5_000);
  expect(screen.getByText(long)).toBeVisible();
});

test.each([
  ["a look that fails keeps the last words, says so, and looks again", {}, /We can’t see how it is doing right now/, null],
  ["a busy or paused answer in Azizam's own words is shown and is no lost connection",
    { error: { message: "Azizam is paused right now.", details: { layer: "gateway" } } }, /Azizam is paused right now\./, /We can’t see how it is doing/],
])("%s", async (_name, body, shown, absent) => {
  answer = { queue_position: 1 };
  await show();
  status = 503;
  refusal = body;
  await look(5_000);
  expect(screen.getByText("Waiting its turn. 1 ahead of you.")).toBeVisible();
  expect(screen.getByText(shown)).toBeVisible();
  if (absent) expect(screen.queryByText(absent)).toBeNull();
  status = 200;
  answer = { queue_position: 0 };
  await look(10_000);
  expect(screen.getByText("Waiting its turn. You are next.")).toBeVisible();
  expect(screen.queryByText(/We can’t see how it is doing/)).toBeNull();
});

test("a job that nobody keeps any more is said to be lost sight of, and is not asked for again", async () => {
  status = 404;
  await show();
  expect(screen.getByRole("link", { name: "Open Library" })).toHaveAttribute("href", "/library/");
  await pass(120_000);
  expect(asked).toHaveBeenCalledTimes(1);
});

test("without a sign-in the job is read with the key", async () => {
  const readWithKey = vi.fn(async () => ({ ...first, status: "in_progress" }));
  await show({ readWithKey }, false);
  expect(asked).not.toHaveBeenCalled();
  expect(readWithKey).toHaveBeenCalledTimes(1);
  expect(screen.getByText("Making your video.")).toBeVisible();
});

test("accepted work is not unsaved work: leaving says that it goes on", async () => {
  const { view } = await show();
  expect(unsavedWorkNow()).toEqual([]);
  expect(keptWorkLines()).toEqual(["Your video will keep going and will be in your Library."]);
  answer = { status: "succeeded" };
  await look(5_000);
  expect(keptWorkLines()).toEqual([]);
  view.unmount();
});

test("a failure that cannot work a second time offers to edit it, not to send it again", async () => {
  answer = { status: "failed", error: "engine_error", retryable: false };
  const { onTryAgain } = await show();
  expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  expect(screen.getByRole("button", { name: "Edit and run again" })).toBeVisible();
  expect(onTryAgain).not.toHaveBeenCalled();
});
