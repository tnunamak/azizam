import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { takeHomeHandoff } from "@/app/_home/handoff";
import { ViewerContext } from "@/components/shell/session";
import type { LongJob } from "./job-notices";
import { rememberSent } from "./sent-work";
import { UnfinishedWork } from "./unfinished-work";

const mocks = vi.hoisted(() => ({ dismissFailures: vi.fn(), requestHistoryRecord: vi.fn() }));
vi.mock("@/lib/account-api", () => ({
  accountApi: { dismissFailures: mocks.dismissFailures, requestHistoryRecord: mocks.requestHistoryRecord },
}));

const HOUR = 3600;
const now = Math.floor(Date.now() / 1000);
const failed = (id: string, more: Partial<LongJob> = {}): LongJob => ({
  job_id: id, intent: "video.generate", status: "failed", created_at: now - 2 * HOUR, updated_at: now - HOUR,
  assets: [], error: "There was not enough room to make this video.", retryable: true, ...more,
});
let jobs: LongJob[] = [];
/** What the gateway keeps: "person job". Each page that is opened is another device of that person. */
const kept = new Set<string>();
let signedIn = "";
const clients: QueryClient[] = [];

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  jobs = [];
  kept.clear();
  mocks.requestHistoryRecord.mockReset();
  mocks.dismissFailures.mockReset().mockImplementation(async (ids: string[]) => {
    ids.forEach((id) => kept.add(`${signedIn} ${id}`));
    return { dismissed: ids };
  });
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    jobs: jobs.map((job) => (kept.has(`${signedIn} ${job.job_id}`) ? { ...job, dismissed: true } : job)),
  })));
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  vi.unstubAllGlobals();
  takeHomeHandoff(null);
});

function show(person: string | null = "alice", except?: string) {
  signedIn = person ?? "";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  const viewer = { authenticated: person !== null, id: person ?? undefined, name: "", email: null, role: "member" as const, admin: false };
  const view = render(
    <QueryClientProvider client={client}>
      <ViewerContext.Provider value={viewer}>
        <main>
          <h1>Library</h1>
          <UnfinishedWork except={except} />
        </main>
      </ViewerContext.Provider>
    </QueryClientProvider>,
  );
  // A link in jsdom goes nowhere; the click handlers still run.
  view.container.addEventListener("click", (event) => event.preventDefault());
  return { ...view, client };
}
const answered = (client: QueryClient) =>
  waitFor(() => expect(client.getQueryData(["person-jobs", "alice", "unfinished"])).toBeDefined());

test("a failure stays, with its reason, until it is dismissed, and then on every device", async () => {
  jobs = [failed("mj_1"), failed("mj_2", { status: "succeeded" }), failed("mj_3", { status: "running" }), failed("mj_4", { status: "canceled" })];
  const first = show();
  expect(await screen.findByText("Your video didn’t finish:")).toBeVisible();
  expect(screen.getAllByRole("listitem")).toHaveLength(1);
  expect(screen.getByText(/There was not enough room to make this video\./)).toBeVisible();
  first.unmount();
  const second = show();
  fireEvent.click(await screen.findByRole("button", { name: "Dismiss: your video didn’t finish" }));
  expect(screen.queryByText(/didn’t finish/)).toBeNull();
  expect(screen.getByRole("heading", { name: "Library" })).toHaveFocus();
  second.unmount();
  localStorage.clear();
  sessionStorage.clear();
  const third = show();
  await answered(third.client);
  expect(screen.queryByText(/didn’t finish/)).toBeNull();
});

test("the text of the program behind the gateway is not shown", async () => {
  jobs = [failed("mj_1", { error: "media job executor error: KeyError 'latent'" })];
  show();
  expect(await screen.findByText(/Something went wrong and we don’t know what\./)).toBeVisible();
  expect(document.body).not.toHaveTextContent("KeyError");
});

test("Try again hands over the same words and photo, and the failure stays until the new request is accepted", async () => {
  jobs = [failed("mj_1")];
  const photo = new File(["p"], "fox.png", { type: "image/png" });
  rememberSent("alice", { jobId: "mj_1", tab: "workflow", model: "wf-video", prompt: "a red fox", values: { prompt: "a red fox" } }, { image: photo });
  show();
  expect(await screen.findByText("“a red fox”")).toBeVisible();
  const again = screen.getByRole("link", { name: "Try again" });
  expect(again).toHaveAttribute("href", "/try?capability=workflow&workflow=wf-video");
  fireEvent.click(again);
  expect(takeHomeHandoff("workflow")).toMatchObject({ values: { prompt: "a red fox" }, files: [photo], failedJob: "mj_1" });
  expect(screen.getByText("Your video didn’t finish:")).toBeVisible();
  expect(mocks.dismissFailures).not.toHaveBeenCalled();
});

test("a request refused for what it asks is changed first, so its failure stays until something is sent", async () => {
  jobs = [failed("mj_1", { error: "This photo is too small.", error_category: "invalid_input" })];
  rememberSent("alice", { jobId: "mj_1", tab: "workflow", model: "wf-video", prompt: "a red fox", values: { prompt: "a red fox" } });
  show();
  fireEvent.click(await screen.findByRole("link", { name: "Edit and run again" }));
  expect(takeHomeHandoff("workflow")).toMatchObject({ hold: true });
  expect(screen.getByText("Your video didn’t finish:")).toBeVisible();
});

test("words that were not kept are not offered again, and the card says so", async () => {
  jobs = [failed("mj_1")];
  rememberSent("alice", { jobId: "mj_1", tab: "workflow", model: "wf-video", prompt: "a secret", forgotten: true });
  show();
  expect(await screen.findByText("You chose not to keep the words, so you need to write them again.")).toBeVisible();
  expect(document.body).not.toHaveTextContent("a secret");
});

test("three are shown at a time, all can be dismissed at once, and focus moves to the next card", async () => {
  jobs = ["mj_1", "mj_2", "mj_3", "mj_4"].map((id) => failed(id));
  show();
  const buttons = await screen.findAllByRole("button", { name: /^Dismiss: / });
  expect(buttons).toHaveLength(3);
  act(() => buttons[0].focus());
  fireEvent.click(buttons[0]);
  expect(document.activeElement?.closest("[data-failed-job]")).toHaveAttribute("data-failed-job", "mj_2");
  expect(screen.getAllByRole("listitem")).toHaveLength(3);
  fireEvent.click(screen.getByRole("button", { name: "Dismiss all 3" }));
  expect(screen.queryByText(/didn’t finish/)).toBeNull();
});

test("one person's dismissals are not another's", async () => {
  jobs = [failed("mj_1")];
  const first = show("alice");
  fireEvent.click(await screen.findByRole("button", { name: /^Dismiss: / }));
  first.unmount();
  show("bob");
  expect(await screen.findByText("Your video didn’t finish:")).toBeVisible();
});

test("a refused dismissal shows the cards again, with a sentence", async () => {
  jobs = [failed("mj_1"), failed("mj_2")];
  mocks.dismissFailures.mockRejectedValue(new Error("refused"));
  show();
  fireEvent.click(await screen.findByRole("button", { name: "Dismiss all 2" }));
  expect(screen.queryByText(/didn’t finish/)).toBeNull();
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t dismiss these. Try again.");
  expect(screen.getAllByRole("listitem")).toHaveLength(2);
  expect(kept.size).toBe(0);
});

test("old failures, the one opened on this page, and a visitor's page show nothing", async () => {
  jobs = [failed("mj_old", { updated_at: now - 8 * 24 * HOUR }), failed("mj_open")];
  const { client, unmount } = show("alice", "mj_open");
  await answered(client);
  expect(screen.queryByText(/didn’t finish/)).toBeNull();
  unmount();
  vi.mocked(fetch).mockClear();
  show(null);
  expect(fetch).not.toHaveBeenCalled();
});

test("on another device the words come from the person's history, and Try again fills them in", async () => {
  jobs = [failed("mj_1", { history_id: "kr_1" })];
  const request = { model: "wf-video", prompt: "a red fox" };
  mocks.requestHistoryRecord.mockResolvedValue({
    record_id: "kr_1", parts: { accepted: { body: request } }, omissions: [], summary: { route: "/v1/videos" },
  });
  show();
  expect(await screen.findByText("“a red fox”")).toBeVisible();
  fireEvent.click(screen.getByRole("link", { name: "Try again" }));
  expect(takeHomeHandoff("workflow")).toMatchObject({ request, hold: true });
  expect(screen.getByText("Your video didn’t finish:")).toBeVisible();
});

test("the tab that sent it does not ask the history, and words it was told to forget stay away", async () => {
  jobs = [failed("mj_1", { history_id: "kr_1" })];
  rememberSent("alice", { jobId: "mj_1", tab: "workflow", model: "wf-video", prompt: "", forgotten: true });
  show();
  expect(await screen.findByText("You chose not to keep the words, so you need to write them again.")).toBeVisible();
  expect(mocks.requestHistoryRecord).not.toHaveBeenCalled();
});

test("Try again waits while the words are still on their way, so it never opens an empty form", async () => {
  jobs = [failed("mj_1", { history_id: "kr_1" })];
  let fail = (_reason: Error) => {};
  mocks.requestHistoryRecord.mockReturnValue(new Promise((_, reject) => { fail = reject; }));
  show();
  expect(await screen.findByRole("button", { name: /again/ })).toBeDisabled();
  expect(screen.queryByRole("link", { name: /again/ })).toBeNull();
  await act(async () => fail(new Error("gone")));
  expect(await screen.findByRole("link", { name: /again/ })).toBeInTheDocument();
});

test("a history that cannot be read leaves the failure, its reason and Try again", async () => {
  jobs = [failed("mj_1", { history_id: "kr_1" })];
  mocks.requestHistoryRecord.mockRejectedValue(new Error("gone"));
  show();
  expect(await screen.findByText(/There was not enough room to make this video\./)).toBeVisible();
  await waitFor(() => expect(mocks.requestHistoryRecord).toHaveBeenCalledWith("kr_1"));
  expect(screen.getByRole("link", { name: "Try again" })).toHaveAttribute("href", "/try?capability=video");
});

test("a failure that cannot work a second time goes back to the form, also without a reason", async () => {
  jobs = [failed("mj_1", { error: "raw_error", retryable: false })];
  show();
  expect(await screen.findByRole("link", { name: "Edit and run again" })).toBeVisible();
  expect(screen.queryByRole("link", { name: "Try again" })).toBeNull();
});
