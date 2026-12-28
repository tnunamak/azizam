import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import TryPage from "./page";
import { JobsMode } from "./jobs-panel";

const mocks = vi.hoisted(() => ({ tryKey: vi.fn(), useInTry: vi.fn(), cancelJob: vi.fn() }));
vi.mock("@google/model-viewer", () => ({}));
vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams() }));
vi.mock("@/components/shell/session", () => ({
  useViewer: () => ({ role: "member", name: "Alex", id: "person-1", authenticated: true }),
}));
vi.mock("@/lib/account-api", () => ({
  accountApi: {
    session: async () => ({ authenticated: true, apps: [] }),
    tryKey: mocks.tryKey,
    useInTry: mocks.useInTry,
    cancelJob: mocks.cancelJob,
    promptMemory: async () => ({ prompt_memory: null }),
    requestHistory: async () => ({ keep: true, retention: "7_days", parts: [], choices: [], allowed_parts: [], notice_due: false }),
  },
}));

const split = {
  id: "audio.separate",
  label: "Song parts",
  words: { action: "Split into parts", help: "Split a song into parts.", choice: "Which parts", running: "Splitting your song" },
  models: [{ id: "two", name: "Vocals and instruments" }, { id: "four", name: "Four parts" }],
  files: [{ name: "audio", accepts: ["audio/*"], required: true }],
};
const plain = {
  id: "image.trace-lines",
  label: "Image trace lines",
  words: {},
  models: [{ id: "tracer-v1" }],
  files: [{ name: "picture", accepts: ["image/*"], required: true }, { name: "style_guide", accepts: ["image/*"], required: false }],
};

let job: Record<string, unknown>;
let submitted: Record<string, unknown>[];
let refusal: Response | null;
let offered: unknown[];

beforeEach(() => {
  sessionStorage.clear();
  for (const name of ["hasPointerCapture", "scrollIntoView"])
    Object.defineProperty(HTMLElement.prototype, name, { configurable: true, value: () => false });
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:x"), revokeObjectURL: vi.fn() }));
  mocks.tryKey.mockResolvedValue({ id: "key", api_key: "secret", reused: false, app_name: "Try" });
  submitted = [];
  refusal = null;
  offered = [split];
  job = { job_id: "job-1", intent: "audio.separate", status: "running", created_at: 1, updated_at: 1, assets: [] };
  vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
    const url = String(input);
    if (url === "/v1/assets") return Response.json({ id: `up_${((init!.body as FormData).get("file") as File).name}` });
    if (url.startsWith("/me/api/media?"))
      return Response.json({ assets: [{ asset_id: "aud_song", kind: "audio", media_type: "audio/wav", prompt: "A slow song", duration_s: 3, size_bytes: 40, created_at: 1_760_000_000 }], next_cursor: null });
    if (url.endsWith("/download")) return Response.json({ download_url: "/song.wav" });
    if (url === "/song.wav")
      return new Response(new TextEncoder().encode("RIFF0000WAVEfmt 0000000000000000"), { headers: { "content-type": "audio/wav" } });
    if (url === "/gateway/v1/media/jobs") {
      submitted.push(JSON.parse(String(init!.body)));
      return refusal ?? Response.json({ id: "job-1", status: "queued" }, { status: 202 });
    }
    if (url === "/me/api/jobs/job-1") return Response.json({ job });
    if (url.startsWith("/me/api/media/")) {
      const id = url.split("/")[4];
      return Response.json({ asset: { asset_id: id, kind: "audio", media_type: "audio/flac", file_name: `${id}.flac`, download_url: `/files/${id}` } });
    }
    if (url.startsWith("/me/api/models/catalog"))
      return Response.json({ aliases: [], models: [{ id: "chat-a", name: "Chat", capabilities: ["chat"], locality: "local" }], jobs: offered });
    return Response.json({ workflows: [] });
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const page = (children: React.ReactNode) =>
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{children}</QueryClientProvider>);
const panel = (offers = [split] as React.ComponentProps<typeof JobsMode>["offers"]) =>
  page(<JobsMode offers={offers} personId="person-1" getSecret={async () => "secret"} />);
const songFile = () => new File(["RIFF"], "song.wav", { type: "audio/wav" });
const chooseFile = (user: ReturnType<typeof userEvent.setup>, field: string, file: File) =>
  user.upload(within(screen.getByRole("group", { name: field })).getByRole("button", { name: "Choose a file" })
    .closest("[role=group]")!.querySelector<HTMLInputElement>("[data-media-file-input]")!, file);

test("a file and a choice are run, and each named part can be played and downloaded", async () => {
  const user = userEvent.setup();
  panel();
  await chooseFile(user, "Audio", songFile());
  await user.click(screen.getByRole("combobox", { name: "Which parts" }));
  await user.click(await screen.findByRole("option", { name: "Four parts" }));
  job = { ...job, status: "succeeded", assets: [{ asset_id: "a1", name: "vocals" }, { asset_id: "a2", name: "lead_guitar" }] };
  await user.click(screen.getByRole("button", { name: "Split into parts" }));
  const vocals = await screen.findByRole("group", { name: "Vocals" });
  expect(submitted).toEqual([{ intent: "audio.separate", model: "four", input: {}, files: { audio: { asset_id: "up_song.wav" } } }]);
  expect(await within(vocals).findByRole("link", { name: "Download Vocals" })).toHaveAttribute("download", "a1.flac");
  expect(vocals.querySelector("audio")).toHaveAttribute("src", "/files/a1");
  expect(screen.getByRole("group", { name: "Lead guitar" })).toBeVisible();
});

test("a run in progress is found again after a reload, and can be canceled", async () => {
  const user = userEvent.setup();
  panel();
  await chooseFile(user, "Audio", songFile());
  await user.click(screen.getByRole("button", { name: "Split into parts" }));
  await screen.findByText(/Splitting your song/);
  cleanup();
  panel();
  expect(await screen.findByText(/Splitting your song/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Split into parts" })).toBeDisabled();
  mocks.cancelJob.mockImplementation(async () => { job = { ...job, status: "canceled" }; });
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(mocks.cancelJob).toHaveBeenCalledExactlyOnceWith("job-1");
  expect(await screen.findByText("Canceled.")).toBeVisible();
  expect(submitted).toHaveLength(1);
});

test("a pause while the file is worked on is said in the gateway's words, not as a lost connection", async () => {
  const user = userEvent.setup();
  panel();
  await chooseFile(user, "Audio", songFile());
  const serve = vi.mocked(fetch).getMockImplementation()!;
  vi.mocked(fetch).mockImplementation(async (input, init) =>
    String(input) === "/me/api/jobs/job-1"
      ? Response.json({ error: { message: "Sound is paused until 10 PM.", code: "service_paused" } }, { status: 503 })
      : serve(input, init));
  await user.click(screen.getByRole("button", { name: "Split into parts" }));
  expect(await screen.findByText("Sound is paused until 10 PM.")).toBeVisible();
  expect(screen.queryByText("Reconnecting…")).toBeNull();
  expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
});

test("a song from the Library is used as it is, not uploaded again", async () => {
  const user = userEvent.setup();
  panel();
  await user.click(screen.getByRole("button", { name: "Choose from Library" }));
  await user.click(await screen.findByRole("button", { name: /A slow song/ }));
  await screen.findByRole("button", { name: /Replace/ });
  await user.click(screen.getByRole("button", { name: "Split into parts" }));
  await screen.findByText(/Splitting your song/);
  expect(mocks.useInTry).toHaveBeenCalledExactlyOnceWith("aud_song");
  expect(submitted).toEqual([{ intent: "audio.separate", model: "two", input: {}, files: { audio: { asset_id: "aud_song" } } }]);
});

test("a missing file and a refusal are said in words", async () => {
  const user = userEvent.setup();
  panel();
  await user.click(screen.getByRole("button", { name: "Split into parts" }));
  expect(screen.getByRole("alert")).toHaveTextContent("Choose a file for Audio first.");
  refusal = Response.json({ error: { code: "x", message: "Your plan does not include this." } }, { status: 403 });
  await chooseFile(user, "Audio", songFile());
  await user.click(screen.getByRole("button", { name: "Split into parts" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Your plan does not include this.");
});

test("a file the gateway would refuse for its size is stopped before it is uploaded", async () => {
  const user = userEvent.setup();
  panel();
  const long = songFile();
  Object.defineProperty(long, "size", { value: 65 * 1024 * 1024 });
  await chooseFile(user, "Audio", long);
  expect((await screen.findAllByText(/64 MB/)).length).toBeGreaterThan(0);
  await user.click(screen.getByRole("button", { name: "Split into parts" }));
  expect(screen.getByText("Choose a file for Audio first.")).toBeVisible();
  expect(submitted).toEqual([]);
});

test("a job nobody wrote words for still has a form, and optional files may stay empty", async () => {
  const user = userEvent.setup();
  panel([split, plain]);
  await user.click(screen.getByRole("combobox", { name: "What to do" }));
  await user.click(await screen.findByRole("option", { name: "Image trace lines" }));
  await chooseFile(user, "Picture", new File(["x"], "cat.png", { type: "image/png" }));
  expect(screen.getByRole("group", { name: "Style guide (optional)" })).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Run" }));
  await screen.findByText(/Working on it/);
  expect(submitted).toEqual([{ intent: "image.trace-lines", model: "tracer-v1", input: {}, files: { picture: { asset_id: "up_cat.png" } } }]);
});

test("Try has a tab named by the offer, and none without one", async () => {
  page(<TryPage />);
  expect(await screen.findByRole("tab", { name: "Song parts" })).toBeVisible();
  cleanup();
  offered = [];
  page(<TryPage />);
  await screen.findByRole("combobox", { name: "Model" });
  expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).not.toContain("Song parts");
  expect(screen.queryByRole("tab", { name: "More tools" })).toBeNull();
});

test("starting one part stops the part that is playing", async () => {
  const user = userEvent.setup();
  panel();
  await chooseFile(user, "Audio", songFile());
  job = { ...job, status: "succeeded", assets: [{ asset_id: "a1", name: "vocals" }, { asset_id: "a2", name: "drums" }] };
  await user.click(screen.getByRole("button", { name: "Split into parts" }));
  const result = screen.getByRole("region", { name: "Song parts result" });
  await waitFor(() => expect(result.querySelectorAll("audio")).toHaveLength(2));
  const [vocals, drums] = Array.from(result.querySelectorAll("audio"));
  const stops = [vocals, drums].map((player) => vi.spyOn(player, "pause").mockImplementation(() => {}));
  fireEvent.play(drums);
  expect(stops[0]).toHaveBeenCalledOnce();
  expect(stops[1]).not.toHaveBeenCalled();
});
