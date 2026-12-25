import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import TryPage from "@/app/try/page";

const account = vi.hoisted(() => ({
  session: vi.fn(),
  tryKey: vi.fn(),
  revokeKey: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock("@/lib/account-api", () => ({ accountApi: account }));

const models = {
  aliases: [],
  models: [
    {
      id: "chat",
      name: "Chat model",
      capabilities: ["chat"],
      locality: "local",
    },
  ],
};
const workflows = {
  workflows: [
    { id: "workflow", title: "Working workflow", inputs: [], outputs: [] },
  ],
};
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
const fetchMock = vi.fn();

beforeEach(() => {
  account.session.mockResolvedValue({
    authenticated: true,
    apps: [{ id: "try", name: "Try" }],
  });
  account.tryKey.mockResolvedValue({ id: "try-key", api_key: "test-key", reused: false, app_name: "Try", expires_at: 0 });
  fetchMock
    .mockReset()
    .mockImplementation(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST")
        return json({ error: { message: "Request failed" } }, 500);
      return json(url.includes("workflows") ? workflows : models);
    });
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

it("a failure that can pass offers Try again, which sends the same request again", async () => {
  const user = userEvent.setup();
  render(<TryPage />);
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Chat model"),
  );
  await user.click(screen.getByRole("button", { name: "Try an example" }));
  await user.click(screen.getByRole("button", { name: "Run" }));
  // The answer's own text is not a sentence for people, so it is not shown.
  expect(await screen.findByText("Something went wrong and we don’t know what. Your words are still here. Try again.")).toBeVisible();
  expect(screen.queryByText("Request failed")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Try again" }));
  const sent = () => fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
  await waitFor(() => expect(sent()).toHaveLength(2));
  expect(sent()[1][1].body).toBe(sent()[0][1].body);
});

it("a request refused for what it asks offers Edit and run again, which repeats nothing", async () => {
  const user = userEvent.setup();
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) =>
    init?.method === "POST"
      ? json({ error: { message: "This prompt is too long." } }, 422)
      : json(url.includes("workflows") ? workflows : models));
  render(<TryPage />);
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Chat model"),
  );
  const promptBox = screen.queryByRole("textbox", { name: /^(Prompt|Question)$/ }) as HTMLTextAreaElement | null;
  if (promptBox && promptBox.value === "") await user.click(screen.getByRole("button", { name: "Try an example" }));
  await user.click(screen.getByRole("button", { name: "Run" }));
  expect(await screen.findByText("This prompt is too long.")).toBeVisible();
  // The old "Try again" reloaded the model list and left the failure in
  // place, which read as a retry that failed.
  expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  const calls = fetchMock.mock.calls.length;
  await user.click(screen.getByRole("button", { name: "Edit and run again" }));
  expect(fetchMock.mock.calls.length).toBe(calls);
  expect(
    fetchMock.mock.calls.filter(([, init]) => init?.method === "POST"),
  ).toHaveLength(1);
  expect(screen.getByRole("textbox", { name: "Prompt" })).toHaveFocus();
  expect(screen.getByText("This prompt is too long.")).toBeVisible();
  expect(account.tryKey).toHaveBeenCalledTimes(1);
  expect(account.revokeKey).not.toHaveBeenCalled();
});

it.each(["model", "workflow"])(
  "%s metadata retry only reloads the failed catalog",
  async (section) => {
    let failing = true;
    fetchMock.mockImplementation(async (url: string) => {
      const isFailedSection =
        section === "workflow"
          ? url.includes("workflows")
          : url.includes("models");
      if (failing && isFailedSection) return json({}, 500);
      return json(url.includes("workflows") ? workflows : models);
    });
    const user = userEvent.setup();
    render(<TryPage />);
    if (section === "workflow")
      await user.click(screen.getByRole("tab", { name: "Videos and more" }));
    expect(
      await screen.findByText(
        section === "workflow"
          ? "Couldn’t load the workflows"
          : "Couldn’t load the models",
      ),
    ).toBeVisible();
    const retry = screen.getByRole("button", { name: /^Try again/ });
    failing = false;
    fetchMock.mockClear();
    await user.click(retry);
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent(
        section === "workflow" ? "Working workflow" : "Chat model",
      ),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][1]?.method).not.toBe("POST");
    expect(account.tryKey).not.toHaveBeenCalled();
  },
);

it.each([
  "x-azizam-receipt-id",
  "x-azizam-request-id",
  "x-request-id",
  "payload",
  "missing",
])("failed request retains status, time and %s receipt context", async (source) => {
  let now = 100;
  const clock = vi.spyOn(performance, "now").mockImplementation(() => now);
  const requestId = "failed-request";
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      now += 42;
      const response = json(
        {
          error: { message: "This prompt is too long." },
          ...(source === "payload" ? { request_id: requestId } : {}),
        },
        422,
      );
      if (source !== "payload" && source !== "missing")
        response.headers.set(source, requestId);
      return response;
    }
    return json(url.includes("workflows") ? workflows : models);
  });
  try {
    const user = userEvent.setup();
    render(<TryPage />);
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Chat model"),
    );
    const promptBox = screen.queryByRole("textbox", { name: /^(Prompt|Question)$/ }) as HTMLTextAreaElement | null;
    if (promptBox && promptBox.value === "") await user.click(screen.getByRole("button", { name: "Try an example" }));
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(await screen.findByText("This prompt is too long.")).toBeVisible();
    // Status and time are technical: folded, not in the card (PF-006).
    expect(screen.getByText(/HTTP 422 · 42 ms/)).not.toBeVisible();
    await user.click(screen.getByText("Technical details"));
    expect(screen.getByText(/HTTP 422 · 42 ms/)).toBeVisible();
    if (source === "missing") {
      expect(screen.queryByRole("link")).not.toBeInTheDocument();
    } else {
      expect(screen.getByRole("link")).toHaveAttribute(
        "href",
        expect.stringContaining(requestId),
      );
    }
    const reads = fetchMock.mock.calls.filter(
      ([, init]) => init?.method !== "POST",
    ).length;
    await user.click(screen.getByRole("button", { name: "Edit and run again" }));
    expect(
      fetchMock.mock.calls.filter(([, init]) => init?.method !== "POST"),
    ).toHaveLength(reads);
    expect(
      fetchMock.mock.calls.filter(([, init]) => init?.method === "POST"),
    ).toHaveLength(1);
    expect(screen.getByText(/HTTP 422 · 42 ms/)).toBeInTheDocument();
  } finally {
    clock.mockRestore();
  }
});

it.each([false, true, undefined])("honors workflow availability %s in the picker and Run action", async (available) => {
  // The same member wording as the Workflows page (lib/workflow-availability).
  const reason = "Not available right now. The person who manages Azizam can set it up.";
  fetchMock.mockImplementation(async (url: string) => json(url.includes("workflows") ? {
    workflows: [{
      ...workflows.workflows[0],
      ...(available === undefined ? {} : { availability: { available, status: available ? "ready" : "unavailable", reason_code: available ? "ready" : "unavailable_disabled" } }),
    }],
  } : models));
  const user = userEvent.setup();
  render(<TryPage />);
  await user.click(screen.getByRole("tab", { name: "Videos and more" }));
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Working workflow"));
  const run = screen.getByRole("button", { name: "Run" });
  if (available === false) {
    expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Working workflow · Unavailable");
    expect(run).toBeDisabled();
    expect(run.nextElementSibling).toHaveTextContent(reason);
    expect(screen.getByText(reason)).toBeVisible();
    await user.click(run);
    expect(account.tryKey).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
  } else {
    expect(screen.getByRole("combobox", { name: "Model" })).not.toHaveTextContent("Unavailable");
    expect(run).toBeEnabled();
    expect(screen.queryByText(reason)).toBeNull();
  }
});
