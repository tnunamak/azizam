import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import LibraryPage from "./page";

const state = vi.hoisted(() => ({
  jobs: [] as unknown[],
  tryKey: vi.fn(),
  useInTry: vi.fn(),
  cancelJob: vi.fn(),
}));

vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams() }));
vi.mock("@/components/shell/session", () => ({
  useViewer: () => ({ role: "member", name: "Alex", id: "person-1" }),
}));
vi.mock("@/lib/product-api", () => ({
  productApi: {
    home: async () => ({ receipts: [], user: { id: "person-1" } }),
    models: async () => ({ aliases: [], models: [] }),
    tryJobs: async () => state.jobs,
  },
}));
vi.mock("@/lib/account-api", () => ({
  accountApi: { tryKey: state.tryKey, useInTry: state.useInTry, cancelJob: state.cancelJob, promptMemory: vi.fn().mockResolvedValue({ prompt_memory: null }) },
}));

const split = {
  id: "audio.separate",
  label: "Song parts",
  words: { action: "Split into parts", help: "Split a song.", choice: "Which parts", running: "Splitting your song" },
  models: [{ id: "two", name: "Vocals and instruments" }, { id: "four", name: "Vocals, drums, bass and the rest" }],
  files: [{ name: "audio", accepts: ["audio/*"], required: true }],
};
const song = {
  asset_id: "aud_song", kind: "audio", media_type: "audio/wav", prompt: "A slow song", model: "songs",
  created_at: 1_760_000_000, download_url: "/song.wav", duration_s: 60, size_bytes: 40, request_id: null,
};
const part = (name: string) => ({
  ...song, asset_id: `aud_${name}`, prompt: null, part_name: name, derived_title: `${name} · A slow song`,
  takes_text: false, source_assets: [{ asset_id: "aud_song", name: "A slow song", kind: "audio" }],
});

let assets: unknown[];
let job: Record<string, unknown>;
let submits: { auth: string | null; body: Record<string, unknown> }[];
let gone = false;
let refusal: Response | null;

beforeEach(() => {
  sessionStorage.clear();
  state.jobs = [split];
  state.tryKey.mockResolvedValue({ id: "key-1", api_key: "secret-1", reused: false, app_name: "Try" });
  for (const name of ["hasPointerCapture", "scrollIntoView"])
    Object.defineProperty(HTMLElement.prototype, name, { configurable: true, value: () => false });
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  assets = [song];
  job = { job_id: "job-1", intent: "audio.separate", status: "running", created_at: 1, updated_at: 1, assets: [] };
  submits = [];
  refusal = null;
  gone = false;
  vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
    const url = String(input);
    if (url === "/gateway/v1/media/jobs") {
      submits.push({
        auth: new Headers(init?.headers).get("authorization"),
        body: JSON.parse(String(init?.body)),
      });
      return refusal ?? Response.json({ id: "job-1", status: "queued" }, { status: 202 });
    }
    if (url.startsWith("/me/api/jobs/job-1") && gone) return Response.json({ error: {} }, { status: 404 });
    if (url.startsWith("/me/api/jobs/job-1")) return Response.json({ job });
    if (url.endsWith("/download")) return Response.json({ download_url: "/song.wav" });
    return Response.json({ assets, models: [], next_cursor: null });
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><LibraryPage /></QueryClientProvider>);
  return client;
}

async function openSong(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: /^Open A slow song/ }));
  return screen.findByRole("dialog", { name: "A slow song" });
}

test("a song is split from the Library and its parts are listed with it, playable, by name", async () => {
  const user = userEvent.setup();
  const client = show();
  await openSong(user);
  await user.click(await screen.findByRole("button", { name: "Split into parts" }));
  const ask = await screen.findByRole("dialog", { name: "Split into parts" });
  expect(within(ask).getByRole("radio", { name: "Vocals and instruments" })).toBeChecked();
  await user.click(within(ask).getByRole("radio", { name: "Vocals, drums, bass and the rest" }));
  await user.click(within(ask).getByRole("button", { name: "Split into parts" }));

  expect(await screen.findByText(/Splitting your song/)).toBeVisible();
  expect(submits).toEqual([{
    auth: "Bearer secret-1",
    body: { intent: "audio.separate", model: "four", input: {}, files: { audio: { asset_id: "aud_song" } } },
  }]);
  // The key belongs to Try, so the person gives Try this song before the run; no copy of it is sent.
  expect(state.useInTry).toHaveBeenCalledExactlyOnceWith("aud_song");
  expect(vi.mocked(fetch).mock.calls.some(([url]) => url === "/v1/assets")).toBe(false);
  // One run at a time: the action waits while the song is being split.
  expect(screen.queryByRole("button", { name: "Split into parts" })).toBeNull();

  assets = [part("Vocals"), part("Drums"), song];
  job = { ...job, status: "succeeded", assets: [{ asset_id: "aud_Vocals", name: "vocals" }] };
  await client.invalidateQueries({ queryKey: ["person-job"] });
  const parts = await screen.findByRole("group", { name: "Made from this" });
  expect(within(parts).getByRole("button", { name: "Play Vocals · A slow song" })).toBeVisible();
  expect(within(parts).getAllByRole("button", { name: /^Open / }).map((tile) => tile.getAttribute("aria-label")?.split(" ")[1])).toEqual(["Drums", "Vocals"]);
  await user.click(within(parts).getByRole("button", { name: /^Open Drums/ }));
  expect(await screen.findByRole("dialog", { name: "Drums · A slow song" })).toBeVisible();
});

test("the running split is shown again after the page is left and opened again", async () => {
  const user = userEvent.setup();
  show();
  await openSong(user);
  await user.click(await screen.findByRole("button", { name: "Split into parts" }));
  await user.click(within(await screen.findByRole("dialog", { name: "Split into parts" })).getByRole("button", { name: "Split into parts" }));
  await screen.findByText(/Splitting your song/);
  cleanup();
  show();
  await openSong(user);
  expect(await screen.findByText(/Splitting your song/)).toBeVisible();
  // It can be canceled from here, after one question.
  state.cancelJob.mockImplementation(async () => { job = { ...job, cancel_requested: true }; });
  await user.click(await screen.findByRole("button", { name: "Cancel" }));
  await user.click(screen.getByRole("button", { name: "Cancel the audio" }));
  expect(await screen.findByText("Stopping…")).toBeVisible();
  expect(state.cancelJob).toHaveBeenCalledExactlyOnceWith("job-1");
  expect(submits).toHaveLength(1);

  gone = true; // the gateway no longer keeps the job
  cleanup();
  show();
  await openSong(user);
  expect(await screen.findByRole("button", { name: "Split into parts" })).toBeVisible();
  expect(screen.queryByText(/Splitting your song/)).toBeNull();
});

test("a refusal is shown in the gateway's words and the choice stays open", async () => {
  refusal = Response.json({ error: { code: "busy", message: "The queue is full. Try again in a minute." } }, { status: 429 });
  const user = userEvent.setup();
  show();
  await openSong(user);
  await user.click(await screen.findByRole("button", { name: "Split into parts" }));
  const ask = await screen.findByRole("dialog", { name: "Split into parts" });
  await user.click(within(ask).getByRole("button", { name: "Split into parts" }));
  expect(await within(ask).findByRole("alert")).toHaveTextContent("The queue is full. Try again in a minute.");
});

test("a split that fails says why and can be started again", async () => {
  job = { ...job, status: "failed", error: "The song is too long." };
  const user = userEvent.setup();
  show();
  await openSong(user);
  await user.click(await screen.findByRole("button", { name: "Split into parts" }));
  await user.click(within(await screen.findByRole("dialog", { name: "Split into parts" })).getByRole("button", { name: "Split into parts" }));
  expect(await screen.findByText("The song is too long.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Split into parts" })).toBeVisible();
});

test.each([
  ["nothing is offered", [], song],
  ["the item is a kind the job does not take", [split], { ...song, kind: "image", media_type: "image/png" }],
  ["someone else made it", [split], { ...song, prompt: null, derived_title: "A slow song", source: { kind: "app", label: "App", person_id: "person-2" } }],
])("no action is shown when %s", async (_name, jobs, item) => {
  state.jobs = jobs;
  assets = [item];
  const user = userEvent.setup();
  show();
  const viewer = await openSong(user);
  await within(viewer).findByRole("button", { name: "Download" });
  await waitFor(() => expect(within(viewer).queryByRole("status")).toBeNull());
  expect(screen.queryByRole("button", { name: "Split into parts" })).toBeNull();
});

test("a song the person uploaded can be split; one another person made cannot", async () => {
  const user = userEvent.setup();
  assets = [{ ...song, prompt: null, derived_title: "My upload", source: { kind: "app", label: "Try" } }];
  show();
  await user.click(await screen.findByRole("button", { name: /^Open My upload/ }));
  expect(await screen.findByRole("button", { name: "Split into parts" })).toBeVisible();
  cleanup();
  assets = [{ ...song, prompt: null, derived_title: "Their song", source: { kind: "app", label: "Sam", person_id: "person-2" } }];
  show();
  await user.click(await screen.findByRole("button", { name: /^Open Their song/ }));
  await screen.findByRole("dialog", { name: "Their song" });
  expect(screen.queryByRole("button", { name: "Split into parts" })).toBeNull();
});

test("an uploaded song wears its own name, and a part of it says which part of which song", async () => {
  assets = [{ ...song, prompt: null, derived_title: "Evening tape" }, { ...part("Vocals"), derived_title: "Vocals · Evening tape" }];
  show();
  const words = async (name: RegExp) => (await screen.findByRole("button", { name })).closest("article")!;
  expect(await words(/^Open Evening tape/)).toHaveTextContent("Evening tape");
  expect(await words(/^Open Vocals/)).toHaveTextContent(/Vocals\s*Evening tape/);
});
