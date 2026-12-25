import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ViewerContext } from "@/components/shell/session";
import type { LongJob } from "./job-notices";
import { JobResult } from "./job-result";
import { rememberSent } from "./sent-work";

const mocks = vi.hoisted(() => ({ tryKey: vi.fn(), dismissFailures: vi.fn(), requestHistoryRecord: vi.fn() }));
vi.mock("@/lib/account-api", () => ({
  accountApi: {
    tryKey: mocks.tryKey, dismissFailures: mocks.dismissFailures, requestHistoryRecord: mocks.requestHistoryRecord,
  },
}));

const now = Math.floor(Date.now() / 1000);
let job: LongJob;
let status = 200;
let cancelStatus = 200;
const cancels = vi.fn();
const clients: QueryClient[] = [];

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  status = 200;
  mocks.dismissFailures.mockReset().mockResolvedValue({ dismissed: [] });
  cancelStatus = 200;
  cancels.mockReset();
  mocks.tryKey.mockReset().mockResolvedValue({ id: "key", api_key: "test-secret", reused: false });
  job = { job_id: "mj_1", intent: "video.generate", status: "running", created_at: now - 90, updated_at: now, assets: [] };
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      cancels(url, new Headers(init.headers).get("authorization"));
      return Response.json({}, { status: cancelStatus });
    }
    return Response.json(status === 200 ? { job } : {}, { status });
  }));
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  vi.unstubAllGlobals();
});

function open() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  render(
    <QueryClientProvider client={client}>
      <ViewerContext.Provider value={{ authenticated: true, id: "alice", name: "Alice", email: null, role: "member", admin: false }}>
        <h1>Library</h1>
        <JobResult jobId="mj_1" />
      </ViewerContext.Provider>
    </QueryClientProvider>,
  );
}

test("work in progress shows its words, its time and Cancel", async () => {
  job = { ...job, phase: "making", making_started_at: now - 40, typical_seconds: 120 };
  rememberSent("alice", { jobId: "mj_1", tab: "workflow", model: "wf-video", prompt: "a red fox" });
  open();
  expect(await screen.findByRole("heading", { name: "Your video" })).toBeVisible();
  expect(screen.getByText("“a red fox”")).toBeVisible();
  expect(screen.getByRole("region", { name: "Job result" })).toHaveTextContent(/Usually about 2 min; 4\d s so far\./);
  expect(screen.getByRole("button", { name: "Cancel" })).toBeVisible();
  // The part that is read out holds no time, so it is heard once.
  expect(screen.getByRole("status")).toHaveTextContent(/^Video is being made$/);
});

test("Cancel asks first, and keeping it cancels nothing", async () => {
  open();
  fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
  const dialog = screen.getByRole("dialog", { name: "Cancel this video?" });
  expect(dialog).toHaveTextContent("What is made so far is thrown away. You can’t undo this.");
  fireEvent.click(within(dialog).getByRole("button", { name: "Keep making it" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(cancels).not.toHaveBeenCalled();
});

test("after a confirmed cancel it says that it is stopping, then that it was canceled", async () => {
  open();
  fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
  job = { ...job, status: "cancel_requested", cancel_requested: true };
  fireEvent.click(screen.getByRole("button", { name: "Cancel the video" }));
  expect(await screen.findByText("Stopping your video.")).toBeVisible();
  expect(screen.queryByText(/Nothing of it will be kept/)).not.toBeInTheDocument();
  expect(cancels).toHaveBeenCalledTimes(1);
  expect(cancels).toHaveBeenCalledWith("/gateway/v1/media/jobs/mj_1/cancel", "Bearer test-secret");
  expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
  job = { ...job, status: "canceled" };
  cleanup();
  open();
  expect(await screen.findByRole("heading", { name: "Video was canceled" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Make it again" })).toHaveAttribute("href", "/try?capability=video");
});

test("work from another app cannot be canceled here, and the question says so and stays open", async () => {
  cancelStatus = 404;
  open();
  fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
  fireEvent.click(screen.getByRole("button", { name: "Cancel the video" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("This was started in another app, so you can only cancel it there.");
  expect(screen.getByRole("dialog")).toBeVisible();
});

test("words that were not kept are named as such", async () => {
  rememberSent("alice", { jobId: "mj_1", tab: "workflow", model: "wf-video", prompt: "a secret", forgotten: true });
  open();
  expect(await screen.findByText("You chose not to keep the words.")).toBeVisible();
  expect(document.body).not.toHaveTextContent("a secret");
});

test("a failed one gives its reason, and Dismiss closes it and keeps the keyboard on the page", async () => {
  job = { ...job, status: "failed", error: "There was not enough room to make this video." };
  open();
  expect(await screen.findByText("Your video didn’t finish:")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: /^Dismiss: / }));
  expect(screen.queryByText("Your video didn’t finish:")).toBeNull();
  expect(screen.getByRole("heading", { name: "Library" })).toHaveFocus();
  expect(mocks.dismissFailures).toHaveBeenCalledWith(["mj_1"]);
});

test("a failed one comes back with a sentence when the gateway refuses to dismiss it", async () => {
  job = { ...job, status: "failed", error: "There was not enough room to make this video." };
  mocks.dismissFailures.mockRejectedValue(new Error("refused"));
  open();
  fireEvent.click(await screen.findByRole("button", { name: /^Dismiss: / }));
  expect(screen.queryByText("Your video didn’t finish:")).toBeNull();
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t dismiss this. Try again.");
  expect(screen.getByText("Your video didn’t finish:")).toBeVisible();
});

test("a job that is not there any more says where to look", async () => {
  status = 404;
  open();
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("This is not here any more. If it finished, it is in your Library."));
  expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
});

test("work opened on another device shows its words from the history and links to it", async () => {
  job = { ...job, history_id: "kr_1" };
  mocks.requestHistoryRecord.mockResolvedValue({
    record_id: "kr_1", parts: { accepted: { body: { model: "wf-video", prompt: "a red fox" } } }, omissions: [], summary: { route: "/v1/videos" },
  });
  open();
  expect(await screen.findByText("“a red fox”")).toBeVisible();
  expect(screen.getByRole("link", { name: "See what you sent" })).toHaveAttribute("href", "/history?request=kr_1");
});
