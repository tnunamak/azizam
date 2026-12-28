import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import TryPage from "./page";
import { ViewerContext } from "@/components/shell/session";
import { readSent } from "@/components/jobs/sent-work";
const mocks = vi.hoisted(() => ({
  params: new URLSearchParams(),
  session: vi.fn(),
  tryKey: vi.fn(),
  revokeKey: vi.fn(),
  promptMemory: vi.fn().mockResolvedValue({ prompt_memory: null }),
  requestHistory: vi.fn(),
  dismissFailures: vi.fn(),
}));
vi.mock("next/navigation", () => ({ useSearchParams: () => mocks.params }));
vi.mock("@/lib/account-api", () => ({
  accountApi: {
    session: mocks.session,
    tryKey: mocks.tryKey,
    revokeKey: mocks.revokeKey,
    promptMemory: mocks.promptMemory,
    requestHistory: mocks.requestHistory,
    dismissFailures: mocks.dismissFailures,
  },
}));
const response = (body: unknown, ok = true) =>
  ({ ok, status: ok ? 200 : 500, json: async () => body }) as Response;
const models = {
  aliases: [],
  models: [
    {
      id: "chat-a",
      name: "Chat model",
      capabilities: ["chat"],
      locality: "local",
    },
  ],
};
const workflows = {
  workflows: [
    { id: "wf-a", title: "Working workflow", inputs: [], outputs: [] },
  ],
};
const fetchMock = vi.fn();
/** The member's request history choice: on, with the default period (the gateway's data). */
const historyOn = () => ({
  keep: true,
  retention: "7_days",
  parts: ["accepted"],
  choices: ["1_day", "7_days", "30_days"],
  allowed_parts: ["accepted", "received"],
  notice_due: false,
});
beforeEach(() => {
  Object.defineProperty(HTMLElement.prototype, "hasPointerCapture", {
    configurable: true,
    value: () => false,
  });
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
    configurable: true,
    value: () => {},
  });
  // The keep-request-history switch renders on every tab; the switch measures itself with ResizeObserver, which jsdom lacks.
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  mocks.params = new URLSearchParams();
  mocks.promptMemory.mockResolvedValue({ prompt_memory: null });
  mocks.requestHistory.mockResolvedValue(historyOn());
  vi.stubGlobal("fetch", fetchMock);
  fetchMock
    .mockReset()
    .mockImplementation(async (url: string) =>
      response(url.includes("workflows") ? workflows : models),
    );
  mocks.session.mockResolvedValue({
    authenticated: true,
    apps: [{ id: "app", name: "Try" }],
  });
  mocks.tryKey.mockResolvedValue({
    id: "key",
    api_key: "test-secret",
    reused: false,
    app_name: "Try",
  });
  localStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});
test("names the page with exactly one level-one heading", async () => {
  render(<TryPage />);
  expect(screen.getAllByRole("heading", { level: 1 })).toHaveLength(1);
  expect(screen.getByRole("heading", { level: 1, name: "Try" })).toBeVisible();
});

test("Try has no account header: no signed-in name, plan, plan check or refresh", async () => {
  mocks.params = new URLSearchParams("plan=plan-other");
  fetchMock.mockImplementation(async (url: string) => response(
    url.includes("workflows") ? workflows : {
      ...models, access_plan: { id: "plan-account", name: "Family" },
    },
  ));
  render(
    <ViewerContext.Provider value={{ authenticated: true, name: "River", email: null, role: "owner", admin: true }}>
      <TryPage />
    </ViewerContext.Provider>,
  );
  // The model list has loaded once its loading notice is gone; the header, if it still existed, was drawn at once.
  await waitFor(() => expect(screen.queryByRole("status", { name: "Loading models" })).toBeNull());
  expect(screen.queryByText(/Signed in as/)).toBeNull();
  expect(screen.queryByText(/access plan/i)).toBeNull();
  expect(screen.queryByRole("group", { name: "Try access" })).toBeNull();
  expect(screen.queryByRole("link", { name: "Check another plan" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Refresh access" })).toBeNull();
  expect(mocks.tryKey).not.toHaveBeenCalled();
});

test.each([false, true])(
  "recording retry does not mutate credentials (key present: %s)",
  async (withKey) => {
    mocks.params = new URLSearchParams("capability=transcribe");
    fetchMock.mockImplementation(async (url: string) =>
      response(
        url.includes("workflows")
          ? workflows
          : {
              aliases: [],
              models: [{ id: "stt-a", name: "Words", capabilities: ["transcribe"] }],
            },
      ),
    );
    const getUserMedia = vi
      .fn()
      .mockRejectedValue(new Error("Permission denied"));
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: { getUserMedia },
    });
    render(<TryPage />);
    await screen.findByRole("button", { name: "Record" });
    if (withKey) {
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Run" })).toBeEnabled(),
      );
      fireEvent.click(screen.getByRole("button", { name: "Run" }));
      await screen.findByText("Key details");
    }
    const minted = mocks.tryKey.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "Record" }));
    const alert = await screen.findByText(/Recording is not available/);
    fireEvent.click(alert.closest('[role="alert"]')!.querySelector("button")!);
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(2));
    expect(mocks.tryKey).toHaveBeenCalledTimes(minted);
    expect(mocks.revokeKey).not.toHaveBeenCalled();
  },
);
test("equal labels retain each selectable model ID", async () => {
  fetchMock.mockImplementation(async (url: string) =>
    response(
      url.includes("workflows")
        ? workflows
        : {
            aliases: [],
            models: ["provider/a", "provider/b"].map((id) => ({
              id,
              name: "Shared name",
              capabilities: ["chat"],
              provider: "Provider",
              locality: "remote",
            })),
          },
    ),
  );
  render(<TryPage />);
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Shared name"),
  );
  await userEvent.click(screen.getByRole("combobox", { name: "Model" }));
  expect(
    screen
      .getAllByRole("option")
      .filter((option) => option.textContent?.includes("Shared name")),
  ).toHaveLength(2);
  expect(screen.getByRole("option", { name: /Provider B/ })).toBeVisible();
});

test("fallback model list keeps capabilities and leaves unknown rows unclassified", async () => {
  fetchMock.mockImplementation(async (url: string) => {
    if (url.includes("workflows")) return response({ workflows: [] });
    if (url === "/me/api/models/catalog?for=try") return response({}, false);
    if (url === "/openai/v1/models") return response({ data: [
      { id: "new-chat", capability: "chat" },
      { id: "new-picture", capability: "image" },
      {
        id: "new-speech",
        capability: "speech",
        speech_voices: {
          voices: [{ id: "new-voice", name: "New voice" }],
          default_voice: "new-voice",
          allow_other: false,
        },
      },
      { id: "new-unknown" },
    ] });
    return response({ choices: [{ message: { content: "ok" } }] });
  });
  render(<TryPage />);
  await screen.findByText("We couldn’t load the models. Nothing was changed. Try again.");
  // Run waits for a list. Retry prepares the key and reads the fallback.
  expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: /^Try again to load the (models|workflows)$/ }));
  await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
    "/openai/v1/models", expect.anything(),
  ));
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("NEW Chat"),
  );
  expect(screen.getByRole("combobox", { name: "Model" })).not.toHaveTextContent("NEW Picture");
  expect(screen.getByText(/1 model has no supported Try capability/)).toBeVisible();
  await userEvent.click(screen.getByRole("tab", { name: "Make a picture" }));
  expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("NEW Picture");
  expect(screen.getByRole("combobox", { name: "Model" })).not.toHaveTextContent("NEW Unknown");
  await userEvent.click(screen.getByRole("tab", { name: "Read text aloud" }));
  expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("NEW Speech");
  expect(screen.getByRole<HTMLSelectElement>("combobox", { name: "Voice" }).value).toBe("new-voice");
});

test("a dropped connection is asked for once more before the page says the models didn’t load", async () => {
  const reads: string[] = [];
  fetchMock.mockImplementation(async (url: string) => {
    reads.push(url);
    if (reads.filter((read) => read === url).length === 1 && /catalog|workflows/.test(url)) throw new TypeError("Failed to fetch");
    if (url.includes("workflows")) return response({ workflows: [] });
    return response({ aliases: [], models: [{ id: "new-chat", name: "NEW Chat", capabilities: ["chat"], locality: "local" }] });
  });
  render(<TryPage />);
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("NEW Chat"));
  expect(screen.queryByText(/We couldn’t load the models/)).toBeNull();
  expect(reads.filter((read) => read.includes("catalog"))).toHaveLength(2);
});

test.each([
  { evidence: { kind: "missing_model_file" } }, { reason_code: "required_file_missing" },
])("a model whose file is not on this machine is no choice, and an installed one keeps its plain name: %o", async (why) => {
  const missing = { availability: { available: false, status: "unavailable", ...why } };
  const chat = { capabilities: ["chat"], locality: "local", provider: "engine-a" };
  fetchMock.mockImplementation(async (url: string) => response(url.includes("workflows") ? { workflows: [] } : {
    aliases: [{ ...chat, id: "default", name: "Default", alias: true }],
    models: [{ ...chat, ...missing, id: "role:default", name: "Default" }, { ...chat, ...missing, id: "old", name: "Old model" }],
  }));
  render(<TryPage />);
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent(/^Default$/));
  expect(screen.queryByRole("option", { name: /Old model|engine-a/, hidden: true })).toBeNull();
});

test("fallback does not send an unknown model as chat", async () => {
  fetchMock.mockImplementation(async (url: string) => {
    if (url.includes("workflows")) return response({ workflows: [] });
    if (url === "/me/api/models/catalog?for=try") return response({}, false);
    if (url === "/openai/v1/models") return response({ data: [{ id: "new-unknown" }] });
    return response({});
  });
  render(<TryPage />);
  await screen.findByText("We couldn’t load the models. Nothing was changed. Try again.");
  fireEvent.click(screen.getByRole("button", { name: /^Try again to load the (models|workflows)$/ }));
  await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
    "/openai/v1/models", expect.anything(),
  ));
  await screen.findByText(/No chat models are available/);
  expect(screen.getByRole("combobox", { name: "Model" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
  expect(fetchMock.mock.calls.some(([url]) => url === "/openai/v1/chat/completions")).toBe(false);
});

test.each(["unknown", "speech"])(
  "first Run does not send a selected chat model reclassified as %s",
  async (capability) => {
    let catalogReads = 0;
    fetchMock.mockImplementation(async (url: string) => {
      if (url.includes("workflows")) return response({ workflows: [] });
      if (url === "/me/api/models/catalog?for=try") {
        catalogReads += 1;
        return catalogReads === 1
          ? response({ aliases: [], models: [
              { id: "first-chat", name: "First chat", capability: "chat" },
              { id: "second-chat", name: "Second chat", capability: "chat" },
            ] })
          : response({}, false);
      }
      if (url === "/openai/v1/models")
        return response({ data: [
          capability === "speech"
            ? { id: "second-chat", capability: "speech" }
            : { id: "second-chat" },
        ] });
      return response({});
    });
    render(<TryPage />);
    await waitFor(() => expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("First chat"));
    await userEvent.click(screen.getByRole("combobox", { name: "Model" }));
    await userEvent.click(screen.getByRole("option", { name: "Second chat" }));
    expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Second chat");
    await takeExampleIfEmpty();
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() => expect(screen.getByRole("combobox", { name: "Model" })).toBeDisabled());
    expect(fetchMock.mock.calls.some(([url]) => url === "/openai/v1/chat/completions")).toBe(false);
  },
);

test("a missing catalog leaves no invented model selected", async () => {
  fetchMock.mockImplementation(async (url: string) =>
    response(url.includes("workflows") ? workflows : {}, !url.includes("/me/api/models/catalog?for=try")),
  );
  render(<TryPage />);
  await screen.findByText("We couldn’t load the models. Nothing was changed. Try again.");
  expect(screen.getByRole("combobox", { name: "Model" })).toBeDisabled();
  expect(screen.queryByText(/Unverified model/)).toBeNull();
});

test("speech refresh uses the replacement model and its discovered voice", async () => {
  mocks.params = new URLSearchParams("capability=speech");
  let catalogReads = 0;
  fetchMock.mockImplementation(async (url: string) => {
    if (url.includes("workflows")) return response({ workflows: [] });
    if (url === "/me/api/models/catalog?for=try") {
      const next = ++catalogReads > 1;
      return response({ aliases: [], models: [{
        id: next ? "new-speech-b" : "new-speech-a",
        name: next ? "Second voice model" : "First voice model",
        capability: "speech",
        speech_voices: {
          voices: [{ id: next ? "novel-b" : "novel-a", name: next ? "Voice B" : "Voice A" }],
          default_voice: next ? "novel-b" : "novel-a",
          allow_other: false,
        },
      }] });
    }
    return response({});
  });
  render(<TryPage />);
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("First voice model"));
  expect(screen.getByRole<HTMLSelectElement>("combobox", { name: "Voice" }).value).toBe("novel-a");
  await takeExampleIfEmpty();
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => url === "/openai/v1/audio/speech")).toBe(true));
  const call = fetchMock.mock.calls.find(([url]) => url === "/openai/v1/audio/speech");
  expect(JSON.parse((call?.[1] as RequestInit).body as string)).toMatchObject({ model: "new-speech-b", voice: "novel-b" });
});
test.each(["http", "transport"])(
  "workflow %s failure offers retry while model options survive",
  async (kind) => {
    fetchMock.mockImplementation(async (url: string) => {
      if (!url.includes("workflows")) return response(models);
      if (kind === "transport") throw new Error("Network failed");
      return response({}, false);
    });
    render(<TryPage />);
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Chat model"),
    );
    await userEvent.click(screen.getByRole("tab", { name: "Videos and more" }));
    expect(
      await screen.findByText("We couldn’t load the workflows. Nothing was changed. Try again."),
    ).toBeVisible();
    fetchMock.mockImplementation(async () => response(workflows));
    fireEvent.click(
      screen.getByRole("button", { name: /^Try again to load the (models|workflows)$/ }),
    );
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent(
        "Working workflow",
      ),
    );
    expect(
      fetchMock.mock.calls.filter(([url]) => url === "/me/api/models/catalog?for=try"),
    ).toHaveLength(1);
  },
);
test.each(["http", "transport"])(
  "healthy workflows survive model %s failure",
  async (kind) => {
    mocks.params = new URLSearchParams("capability=workflow");
    fetchMock.mockImplementation(async (url: string) => {
      if (url.includes("workflows")) return response(workflows);
      if (kind === "transport") throw new Error("Network failed");
      return response({}, false);
    });
    render(<TryPage />);
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent(
        "Working workflow",
      ),
    );
    await userEvent.click(screen.getByRole("tab", { name: "Chat" }));
    expect(
      await screen.findByText("We couldn’t load the models. Nothing was changed. Try again."),
    ).toBeVisible();
    fetchMock.mockImplementation(async () => response(models));
    fireEvent.click(
      screen.getByRole("button", { name: /^Try again to load the (models|workflows)$/ }),
    );
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Chat model"),
    );
    expect(
      fetchMock.mock.calls.filter(([url]) => url === "/me/api/workflows"),
    ).toHaveLength(1);
  },
);
test("catalogs start concurrently and workflows render before models settle", async () => {
  let finishModels!: (value: Response) => void;
  fetchMock.mockImplementation((url: string) =>
    url.includes("workflows")
      ? Promise.resolve(response(workflows))
      : new Promise<Response>((resolve) => {
          finishModels = resolve;
        }),
  );
  mocks.params = new URLSearchParams("capability=workflow");
  render(<TryPage />);
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Working workflow"),
  );
  expect(fetchMock).toHaveBeenCalledTimes(2);
  await act(async () => finishModels(response(models)));
});
test("navigation aborts old catalogs and ignores late successful responses", async () => {
  let finishOldModels!: (value: Response) => void;
  let finishOldWorkflows!: (value: Response) => void;
  fetchMock
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishOldModels = resolve;
        }),
    )
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishOldWorkflows = resolve;
        }),
    );
  const view = render(<TryPage />);
  const signals = fetchMock.mock.calls
    .slice(0, 2)
    .map(([, options]) => options.signal as AbortSignal);
  mocks.params = new URLSearchParams("workflow=wf-a");
  view.rerender(<TryPage />);
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Working workflow"),
  );
  expect(signals.every((signal) => signal.aborted)).toBe(true);
  await act(async () => {
    finishOldModels(
      response({
        aliases: [],
        models: [{ id: "stale", name: "Stale model", capabilities: ["chat"] }],
      }),
    );
    finishOldWorkflows(
      response({
        workflows: [{ id: "stale-workflow", title: "Stale workflow" }],
      }),
    );
  });
  expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Working workflow");
  await userEvent.click(screen.getByRole("tab", { name: "Chat" }));
  expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Chat model");
  view.unmount();
  expect(
    fetchMock.mock.calls
      .slice(2, 4)
      .every(([, options]) => options.signal.aborted),
  ).toBe(true);
});
test("empty workflow catalog disables the selector and Run", async () => {
  mocks.params = new URLSearchParams("capability=workflow");
  fetchMock.mockImplementation(async (url: string) =>
    response(url.includes("workflows") ? { workflows: [] } : models),
  );
  render(<TryPage />);
  expect(
    await screen.findByText("No workflows are available. Ask the owner."),
  ).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Model" })).toBeDisabled();
  expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent(
    "No options available",
  );
  expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
});

test("an empty decision catalog has no inferred model and cannot run", async () => {
  mocks.params = new URLSearchParams("capability=decide");
  fetchMock.mockImplementation(async (url: string) =>
    response(url.includes("workflows") ? { workflows: [] } : { aliases: [], models: [] }),
  );
  render(<TryPage />);
  expect(await screen.findByText(/No decision models are available/)).toBeVisible();
  expect(screen.getByRole("tab", { name: "Choose an option" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByRole("combobox", { name: "Model" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
  expect(screen.queryByRole("link", { name: "View receipt" })).toBeNull();
  expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
});

// Run is disabled until the model list has loaded, and a click on a disabled
// button does nothing. Wait for it to be enabled, which is the event that
// the list arrived, before pressing it.

function chatReply(body: unknown, requestId?: string) {
  return {
    ...response(body),
    headers: new Headers({
      "content-type": "application/json",
      ...(requestId ? { "x-request-id": requestId } : {}),
    }),
  } as Response;
}
function serveChat(reply: () => Response | Promise<Response>) {
  fetchMock.mockImplementation(async (url: string) => {
    if (url === "/me/api/models/catalog?for=try") return response(models);
    if (url === "/me/api/workflows") return response(workflows);
    if (url.startsWith("/me/api/receipts/")) return response({});
    return reply();
  });
}
test.each([
  [new SyntaxError("invalid json"), "The gateway sent a reply we could not read. Try again."],
  [new TypeError("Failed to fetch"), "The answer did not come back. Edit and run again when you are back online."],
])("a rejected chat body is not an empty answer (%s)", async (error, message) => {
  serveChat(() => ({ ...chatReply(null), json: async () => { throw error; } }) as Response);
  render(<TryPage />);
  await pressRun();
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.queryByText("The gateway returned no reply.")).toBeNull();
});
test.each([
  ["length", "This answer stopped early because it reached its length limit."],
  ["content_filter", "This answer was cut short by a content filter."],
  ["stop", null],
  ["tool_calls", null],
  [undefined, null],
])("chat finish reason %s is shown truthfully", async (finish_reason, note) => {
  serveChat(() => chatReply({ choices: [{ message: { content: "Partial answer" }, finish_reason }] }));
  render(<TryPage />);
  await pressRun();
  expect(await screen.findByText("Partial answer")).toBeVisible();
  if (note) expect(screen.getByText(note)).toBeVisible();
  else expect(screen.queryByText(/This answer (stopped early|was cut short)/)).toBeNull();
});
test("valid JSON without choices still shows no reply", async () => {
  serveChat(() => chatReply({}));
  render(<TryPage />);
  await pressRun();
  expect(await screen.findByText("The gateway returned no reply.")).toBeVisible();
});
test("Copy answer copies the body and labels request snippets", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  serveChat(() => chatReply({ choices: [{ message: { content: "Copy these words" } }] }));
  render(<TryPage />);
  await pressRun();
  fireEvent.click(await screen.findByRole("button", { name: "Copy answer" }));
  await waitFor(() => expect(writeText).toHaveBeenCalledWith("Copy these words"));
  expect(await screen.findByRole("button", { name: "Copied" })).toBeVisible();
  expect(screen.getByText("Copy request as")).toBeVisible();
});
test("pending receipts do not hide answers or attach to a newer run", async () => {
  let finishOld!: (value: Response) => void;
  let runs = 0;
  fetchMock.mockImplementation(async (url: string) => {
    if (url === "/me/api/models/catalog?for=try") return response(models);
    if (url === "/me/api/workflows") return response(workflows);
    if (url === "/me/api/receipts/old") return new Promise<Response>((resolve) => { finishOld = resolve; });
    if (url === "/me/api/receipts/new") return response({});
    const id = ++runs === 1 ? "old" : "new";
    return chatReply({ choices: [{ message: { content: `Answer ${id}` } }] }, id);
  });
  render(<TryPage />);
  await pressRun();
  expect(await screen.findByText("Answer old")).toBeVisible();
  expect(screen.getByText("Checking details...")).toBeVisible();
  await pressRun();
  expect(await screen.findByText("Answer new")).toBeVisible();
  await waitFor(() => expect(screen.getByRole("link", { name: /receipt/i })).toHaveAttribute("href", expect.stringContaining("new")));
  await act(async () => finishOld(response({})));
  expect(screen.getByRole("link", { name: /receipt/i })).toHaveAttribute("href", expect.stringContaining("new"));
});
test("receipt lookup times out after ten seconds and can be retried", async () => {
  let receiptReads = 0;
  serveChat(() => chatReply({ choices: [{ message: { content: "Ready answer" } }] }, "slow"));
  fetchMock.mockImplementation(async (url: string) => {
    if (url === "/me/api/models/catalog?for=try") return response(models);
    if (url === "/me/api/workflows") return response(workflows);
    if (url.startsWith("/me/api/receipts/")) {
      receiptReads += 1;
      return receiptReads === 1 ? new Promise<Response>(() => {}) : response({});
    }
    return chatReply({ choices: [{ message: { content: "Ready answer" } }] }, "slow");
  });
  render(<TryPage />);
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  vi.useFakeTimers();
  try {
    await takeExampleIfEmpty();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Run" })));
    expect(screen.getByText("Ready answer")).toBeVisible();
    await act(async () => vi.advanceTimersByTimeAsync(10_000));
    expect(screen.getByRole("button", { name: "Check again" })).toBeEnabled();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Check again" })));
    expect(screen.getByRole("link", { name: /receipt/i })).toBeVisible();
  } finally {
    vi.useRealTimers();
  }
});
/** A speech answer whose request id has a receipt that never comes back. Returns the signals its receipt fetches carried. */
function speechWithPendingReceipt() {
  const signals: AbortSignal[] = [];
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url.includes("workflows")) return response({ workflows: [] });
    if (url === "/me/api/models/catalog?for=try") {
      return response({ aliases: [], models: [{
        id: "speech-a",
        name: "Voice model",
        capability: "speech",
        speech_voices: { voices: [{ id: "v", name: "Voice" }], default_voice: "v", allow_other: false },
      }] });
    }
    if (url === "/openai/v1/audio/speech") {
      return new Response(new Blob(["RIFF"], { type: "audio/wav" }), {
        status: 200,
        headers: { "content-type": "audio/wav", "x-azizam-request-id": "req_speech_pending" },
      });
    }
    if (url.startsWith("/me/api/receipts/")) {
      if (init?.signal) signals.push(init.signal);
      return new Promise<Response>(() => {});
    }
    return response({});
  });
  return signals;
}
/** jsdom has no object URLs; a finished audio answer needs one to play. */
function stubObjectUrls() {
  const create = vi.fn(() => "blob:try-audio");
  const original = Object.getOwnPropertyDescriptor(URL, "createObjectURL");
  Object.defineProperty(URL, "createObjectURL", { configurable: true, value: create });
  return () => {
    if (original) Object.defineProperty(URL, "createObjectURL", original);
    else Reflect.deleteProperty(URL, "createObjectURL");
  };
}
test("a finished audio result shows before its receipt is looked up", async () => {
  const restoreUrls = stubObjectUrls();
  mocks.params = new URLSearchParams("capability=speech");
  speechWithPendingReceipt();
  render(<TryPage />);
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Voice model"));
  await takeExampleIfEmpty();
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  expect(await screen.findByRole("heading", { name: "Voice result" })).toBeVisible();
  expect(screen.getByLabelText("Generated audio")).toBeInTheDocument();
  expect(screen.getByText("Checking details...")).toBeVisible();
  restoreUrls();
});
test("a receipt check gives up after ten seconds, aborts its request, and offers Check again", async () => {
  const restoreUrls = stubObjectUrls();
  mocks.params = new URLSearchParams("capability=speech");
  const signals = speechWithPendingReceipt();
  render(<TryPage />);
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Voice model"));
  vi.useFakeTimers();
  try {
    await takeExampleIfEmpty();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Run" })));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(screen.getByText("Checking details...")).toBeVisible();
    await act(async () => vi.advanceTimersByTimeAsync(10_000));
    expect(screen.getByText("Receipt couldn’t be checked.")).toBeVisible();
    expect(signals.length).toBeGreaterThan(0);
    expect(signals.every((signal) => signal.aborted)).toBe(true);
    expect(screen.getByRole("button", { name: "Check again" })).toBeEnabled();
  } finally {
    vi.useRealTimers();
    restoreUrls();
  }
});
test("recorded mp4 uploads its real type and filename", async () => {
  mocks.params = new URLSearchParams("capability=transcribe");
  const stt = { aliases: [], models: [{ id: "stt", name: "Words", capability: "transcribe" }] };
  fetchMock.mockImplementation(async (url: string) => {
    if (url === "/me/api/models/catalog?for=try") return response(stt);
    if (url === "/me/api/workflows") return response(workflows);
    return chatReply({ text: "Recorded words" });
  });
  const original = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
  const constructed = vi.fn();
  class FakeRecorder {
    static isTypeSupported = (type: string) => type === "audio/mp4";
    mimeType = "audio/mp4";
    state = "inactive";
    ondataavailable?: (event: { data: Blob }) => void;
    onstop?: () => void;
    constructor(_stream: MediaStream, options?: MediaRecorderOptions) { constructed(options); }
    start() { this.state = "recording"; }
    stop() {
      this.state = "inactive";
      this.ondataavailable?.({ data: new Blob(["sound"], { type: this.mimeType }) });
      this.onstop?.();
    }
  }
  vi.stubGlobal("MediaRecorder", FakeRecorder);
  Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) } });
  const view = render(<TryPage />);
  try {
    fireEvent.click(await screen.findByRole("button", { name: "Record" }));
    fireEvent.click(await screen.findByRole("button", { name: /Stop/ }));
    await pressRun();
    expect(await screen.findByText("Recorded words")).toBeVisible();
    const call = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    const uploaded = (call?.[1].body as FormData).get("file") as File;
    expect(uploaded.type).toBe("audio/mp4");
    expect(uploaded.name).toMatch(/\.(m4a|mp4)$/);
    expect(constructed).toHaveBeenCalledWith({ mimeType: "audio/mp4" });
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    fireEvent.click(screen.getByRole("button", { name: "Copy answer" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("Recorded words"));
  } finally {
    view.unmount();
    if (original) Object.defineProperty(navigator, "mediaDevices", original);
    else Reflect.deleteProperty(navigator, "mediaDevices");
  }
});
test("a workflow removed during key refresh never posts its stale request", async () => {
  mocks.params = new URLSearchParams("capability=workflow");
  let reads = 0;
  fetchMock.mockImplementation(async (url: string) => {
    if (url === "/me/api/workflows") {
      const item = { id: "wf-a", title: "Working workflow", inputs: [], outputs: [],
        example_request: { path: "/v1/workflow-test", body: {} } };
      return response({ workflows: ++reads === 1 ? [item] : [{ ...item, id: "wf-b", title: "Replacement workflow" }] });
    }
    if (url === "/me/api/models/catalog?for=try") return response(models);
    return chatReply({});
  });
  render(<TryPage />);
  await pressRun();
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Replacement workflow"));
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
});
/** A person who has not written a prompt takes the tab's example first. Written words are never replaced. */
async function takeExampleIfEmpty() {
  const box = screen.queryByRole("textbox", { name: /^(Prompt|Question)$/ });
  if (box && (box as HTMLTextAreaElement).value === "") {
    fireEvent.click(screen.getByRole("button", { name: "Try an example" }));
  }
}
/** The example's prompt is an illustration: a workflow gets only what the person writes. */
async function writeWorkflowPrompt(words: string) {
  fireEvent.change(await screen.findByRole("textbox", { name: /^(prompt|Describe the .+)$/i }), { target: { value: words } });
}
async function pressRun() {
  await takeExampleIfEmpty();
  const run = await screen.findByRole("button", { name: "Run" });
  await waitFor(() => expect(run).toBeEnabled());
  fireEvent.click(run);
}
function bearerOfLastRun() {
  const call = fetchMock.mock.calls.findLast(
    ([, init]) => init?.method === "POST",
  );
  return new Headers(call?.[1]?.headers).get("authorization");
}
test("a later visit mints a fresh Try key because the secret stays in page memory", async () => {
  const first = render(<TryPage />);
  await pressRun();
  await screen.findByText("Key details");
  expect(mocks.tryKey).toHaveBeenLastCalledWith(null);
  await waitFor(() => expect(bearerOfLastRun()).toBe("Bearer test-secret"));
  first.unmount();
  expect(localStorage.getItem("azizam.try.key")).toBeNull();

  fetchMock.mockClear();
  render(<TryPage />);
  await pressRun();
  await screen.findByText("Key details");
  expect(mocks.tryKey).toHaveBeenLastCalledWith(null);
  await waitFor(() => expect(bearerOfLastRun()).toBe("Bearer test-secret"));
});
test("an old stored secret is removed unused and Remove this key ends the page key", async () => {
  localStorage.setItem(
    "azizam.try.key",
    JSON.stringify({ id: "old", secret: "old-secret", appName: "Try" }),
  );
  render(<TryPage />);
  expect(localStorage.getItem("azizam.try.key")).toBeNull();
  await pressRun();
  await screen.findByText("Key details");
  expect(mocks.tryKey).toHaveBeenLastCalledWith(null);
  await waitFor(() => expect(bearerOfLastRun()).toBe("Bearer test-secret"));
  fireEvent.click(screen.getByText("Key details"));
  fireEvent.click(screen.getByRole("button", { name: "Remove this key" }));
  await waitFor(() => expect(mocks.revokeKey).toHaveBeenCalledWith("key"));
  expect(localStorage.getItem("azizam.try.key")).toBeNull();
});

// WP-5: a link names a task or a kind of work; Try opens that, or says why it
// cannot, and never quietly opens Chat (PF-001).
const kindWorkflows = {
  workflows: [
    { id: "wf-song", title: "Song maker", capability: "music", aliases: ["song"], inputs: [], outputs: [{ kind: "audio" }] },
    { id: "wf-boom", title: "Boom maker", capability: "sfx", inputs: [], outputs: [{ kind: "audio" }] },
    { id: "wf-pic", title: "Picture tool", capability: "image", inputs: [], outputs: [{ kind: "image" }] },
  ],
};
function serveKinds() {
  fetchMock.mockImplementation(async (url: string) =>
    response(url.includes("workflows") ? kindWorkflows : models),
  );
}
test.each([
  ["music", "Song maker", "Boom maker", "Showing music workflows."],
  ["sfx", "Boom maker", "Song maker", "Showing sound effects workflows."],
  ["audio", "Song maker", "Picture tool", "Choose an audio workflow to make music or sound effects."],
])("a %s link opens only those workflows", async (kind, shown, hidden, line) => {
  mocks.params = new URLSearchParams({ capability: kind, model: "song" });
  serveKinds();
  render(<TryPage />);
  await screen.findByText(line);
  expect(screen.getByRole("tab", { name: "Videos and more" })).toHaveAttribute("aria-selected", "true");
  const picker = screen.getByRole("combobox", { name: "Model" });
  expect(picker).toHaveTextContent(shown);
  await userEvent.click(picker);
  const names = screen.getAllByRole("option").map((option) => option.textContent);
  expect(names.join("|")).not.toContain(hidden);
  expect(names.join("|")).not.toContain("song ·");
  await userEvent.keyboard("{Escape}");
  // The filter is one tap from all workflows.
  await userEvent.click(screen.getByRole("button", { name: "Show all workflows" }));
  expect(screen.queryByText(line)).toBeNull();
  await userEvent.click(screen.getByRole("combobox", { name: "Model" }));
  expect(screen.getAllByRole("option")).toHaveLength(3);
});
test("a video link with no video workflow says so and does not open Chat", async () => {
  mocks.params = new URLSearchParams("capability=video");
  serveKinds();
  render(<TryPage />);
  expect(
    await screen.findByText("No video is available to you right now. Ask the owner about video."),
  ).toBeVisible();
  expect(screen.getByRole("tab", { name: "Chat" })).toHaveAttribute("aria-selected", "false");
  expect(screen.getByRole("tab", { name: "Videos and more" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
});
test("a link to work Try cannot run says so", async () => {
  mocks.params = new URLSearchParams("capability=rerank");
  render(<TryPage />);
  expect(await screen.findByText("Try can’t run reranking. Choose another task.")).toBeVisible();
});

// PF-002: Run waits for the model list and needs a model on it.
test("Run stays off while the models load, after they fail and when none fit", async () => {
  let finish!: (value: Response) => void;
  fetchMock.mockImplementation((url: string) =>
    url.includes("workflows")
      ? Promise.resolve(response(workflows))
      : new Promise<Response>((resolve) => { finish = resolve; }),
  );
  mocks.params = new URLSearchParams("capability=image");
  render(<TryPage />);
  expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
  // The list has chat models only: nothing makes a picture.
  finish(response(models));
  expect(await screen.findByText("No picture models are available. Ask the owner.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
  expect(screen.queryByText(/from your link/)).toBeNull();
});
test("a model in the link is offered with its doubt stated", async () => {
  mocks.params = new URLSearchParams("capability=chat&model=not-listed");
  render(<TryPage />);
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent(
      "from your link, not in your list",
    ),
  );
  expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
});

// PF-003: a phone picks a task from a labelled select with every task in it.
test("the phone task picker lists every task and switches the form", async () => {
  render(<TryPage />);
  const picker = screen.getByRole("combobox", { name: "Task" });
  expect(
    [...(picker as HTMLSelectElement).options].map((option) => option.text),
  ).toEqual([
    "Chat",
    "Make a picture",
    "Read text aloud",
    "Transcribe a recording",
    "Choose an option",
    "Turn text into numbers",
    "Videos and more",
  ]);
  fireEvent.change(picker, { target: { value: "decide" } });
  expect(screen.getByRole("tab", { name: "Choose an option" })).toHaveAttribute("aria-selected", "true");
  // PF-005: the decision form asks in plain words.
  expect(screen.getByText("What is happening?")).toBeVisible();
  expect(screen.queryByText("State")).toBeNull();
});

// PF-004: the empty result says where the result goes, not "Run chat" again.
test("the empty result names where the result appears", async () => {
  render(<TryPage />);
  expect(await screen.findByText("Your result appears here")).toBeVisible();
  expect(screen.queryByText("Run chat")).toBeNull();
});
test("a member's sound effects link reads as a plural", async () => {
  mocks.params = new URLSearchParams("capability=sfx");
  fetchMock.mockImplementation(async (url: string) =>
    response(url.includes("workflows") ? { workflows: [] } : models),
  );
  render(<TryPage />);
  expect(
    await screen.findByText(
      "No sound effects are available to you right now. Ask the owner about sound effects.",
    ),
  ).toBeVisible();
});

test.each(["switch-task", "unmount"] as const)(
  "releases permission granted after %s without starting a recorder",
  async (ending) => {
    mocks.params = new URLSearchParams("capability=transcribe");
    fetchMock.mockImplementation(async (url: string) =>
      response(url.includes("workflows") ? { workflows: [] } : {
        aliases: [],
        models: [
          ...models.models,
          { id: "fixture-stt", name: "Fixture transcription", capabilities: ["transcribe"] },
        ],
      }),
    );
    let finish!: (value: MediaStream) => void;
    const getUserMedia = vi.fn(() => new Promise<MediaStream>((resolve) => {
      finish = resolve;
    }));
    const stop = vi.fn();
    const original = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: { getUserMedia },
    });
    const recorderConstructor = vi.fn();
    vi.stubGlobal("MediaRecorder", recorderConstructor);
    const view = render(<TryPage />);
    try {
      fireEvent.click(await screen.findByRole("button", { name: "Record" }));
      expect(getUserMedia).toHaveBeenCalledTimes(1);
      if (ending === "unmount") view.unmount();
      else await userEvent.setup().click(screen.getByRole("tab", { name: "Chat" }));
      await act(async () => {
        finish({ getTracks: () => [{ stop }] } as unknown as MediaStream);
      });
      expect(stop).toHaveBeenCalledTimes(1);
      expect(recorderConstructor).not.toHaveBeenCalled();
      expect(mocks.tryKey).not.toHaveBeenCalled();
    } finally {
      view.unmount();
      if (original) Object.defineProperty(navigator, "mediaDevices", original);
      else Reflect.deleteProperty(navigator, "mediaDevices");
    }
  },
);

test("serializes pending microphone acquisition and releases the acquired stream", async () => {
  mocks.params = new URLSearchParams("capability=transcribe");
  fetchMock.mockImplementation(async (url: string) =>
    response(url.includes("workflows") ? { workflows: [] } : {
      aliases: [],
      models: [{ id: "fixture-stt", name: "Fixture transcription", capabilities: ["transcribe"] }],
    }),
  );

  const original = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
  const finishers: Array<(stream: MediaStream) => void> = [];
  const getUserMedia = vi.fn(() => new Promise<MediaStream>((resolve) => {
    finishers.push(resolve);
  }));
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia },
  });
  const constructed = vi.fn();
  class FakeRecorder {
    state = "inactive";
    ondataavailable: ((event: BlobEvent) => void) | null = null;
    onstop: (() => void) | null = null;
    constructor(_stream: MediaStream) { constructed(); }
    start() { this.state = "recording"; }
    stop() {
      if (this.state !== "recording") return;
      this.state = "inactive";
      this.onstop?.();
    }
  }
  vi.stubGlobal("MediaRecorder", FakeRecorder);
  const view = render(<TryPage />);
  try {
    const record = await screen.findByRole("button", { name: "Record" });
    fireEvent.click(record);
    fireEvent.click(record);
    // Resolve every request even on the buggy implementation so cleanup is tested.
    const stops = finishers.map(() => vi.fn());
    await act(async () => {
      finishers.forEach((finish, index) => finish({
        getTracks: () => [{ stop: stops[index] }],
      } as unknown as MediaStream));
    });
    view.unmount();
    expect(getUserMedia).toHaveBeenCalledTimes(1);
    expect(constructed).toHaveBeenCalledTimes(1);
    expect(stops).toHaveLength(1);
    expect(stops[0]).toHaveBeenCalledTimes(1);
    expect(mocks.tryKey).not.toHaveBeenCalled();
    expect(mocks.revokeKey).not.toHaveBeenCalled();
  } finally {
    view.unmount();
    if (original) Object.defineProperty(navigator, "mediaDevices", original);
    else Reflect.deleteProperty(navigator, "mediaDevices");
  }
});


function tryJson(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function serveTryRun(body: unknown, status = 200) {
  fetchMock.mockImplementation(async (url: string) => {
    if (url === "/me/api/models/catalog?for=try") return response(models);
    if (url === "/me/api/workflows") return response(workflows);
    return tryJson(body, status);
  });
}

test("a model blocked by the plan shows the returned plan reason", async () => {
  const reason = "Your Starter plan does not include this model. Choose a model on your plan.";
  serveTryRun({ error: { message: reason, details: { layer: "account" } } }, 403);
  render(<TryPage />);
  await pressRun();
  expect(await screen.findByRole("heading", { name: "Your account stopped this request" })).toBeVisible();
  expect(screen.getByText(reason)).toBeVisible();
  expect(screen.queryByRole("heading", { name: "Chat result" })).toBeNull();
  expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
});

/** Try with a workflow whose runs are jobs. `next` answers each look at the job, first the one that accepts it. */
function serveWorkflowJob(
  next: () => { status: string; error?: { message: string } },
  personId?: string,
  moreInputs: Array<{ name: string; type: string; required?: boolean }> = [],
) {
  mocks.params = new URLSearchParams("capability=workflow");
  const seen: string[] = [];
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url === "/me/api/models/catalog?for=try") return response(models);
    if (url === "/me/api/workflows") return response({ workflows: [{
      id: "wf-clip", title: "Clip maker", capability: "video", typical_seconds: 120,
      inputs: [{ name: "prompt", type: "string" }, ...moreInputs],
      outputs: [{ kind: "video" }], example_request: { path: "/v1/videos", body: { prompt: "A red fox" } },
    }] });
    if (url.startsWith("/v1/videos")) seen.push(`${init?.method} ${url}`);
    if (url.endsWith("/content")) return tryJson({ data: [{ url: "/clips/made.mp4", kind: "video" }] });
    if (url.startsWith("/me/api/receipts/") || url.startsWith("/me/api/jobs/")) return tryJson({}, 404);
    return tryJson({ object: "video", id: "video_mj_1", ...next() });
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ViewerContext.Provider value={{ authenticated: Boolean(personId), id: personId, name: "", email: null, role: "member", admin: false }}>
        <TryPage />
      </ViewerContext.Provider>
    </QueryClientProvider>,
  );
  return seen;
}

test("a cancelled workflow job is over: it is not asked for again and can be tried again", async () => {
  const seen = serveWorkflowJob(() => ({ status: "cancelled" }));
  await pressRun();
  expect(await screen.findByRole("heading", { name: "This was canceled" })).toBeVisible();
  expect(seen).toEqual(["POST /v1/videos"]);
  expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
});

test("a video that was accepted appears by itself, under a heading that says what it is", async () => {
  let look = 0;
  const seen = serveWorkflowJob(() => ({ status: look++ < 1 ? "queued" : "completed" }));
  await pressRun();
  expect(await screen.findByRole("heading", { name: "Your video" })).toBeVisible();
  const download = await screen.findByRole("link", { name: "Download video" });
  expect(download).toHaveAttribute("href", "/clips/made.mp4");
  expect(screen.queryByText(/Waiting its turn|Loading it here/)).toBeNull();
  expect(seen).toEqual([
    "POST /v1/videos", "GET /v1/videos/video_mj_1", "GET /v1/videos/video_mj_1/content",
  ]);
});

test("while a video waits, Try says so and that the page can be closed", async () => {
  serveWorkflowJob(() => ({ status: "queued" }));
  await pressRun();
  expect(await screen.findByText(/^Waiting its turn/)).toBeVisible();
  expect(screen.getByText(/^You can close this\. The result will be in your Library\./)).toBeVisible();
});

test("a finished video that does not load says that it is ready, and loads when asked again", async () => {
  serveWorkflowJob(() => ({ status: "completed" }));
  const serve = fetchMock.getMockImplementation()!;
  let down = true;
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) =>
    down && url.endsWith("/content") ? tryJson({ error: { message: "x" } }, 502) : serve(url, init));
  await pressRun();
  expect(await screen.findByRole("heading", { name: "Your video is ready" })).toBeVisible();
  down = false;
  fireEvent.click(screen.getByRole("button", { name: "Load it again" }));
  expect(await screen.findByRole("link", { name: "Download video" })).toHaveAttribute("href", "/clips/made.mp4");
});

test("a late failure to load the last video does not mark the next one as missing", async () => {
  serveWorkflowJob(() => ({ status: "completed" }));
  const serve = fetchMock.getMockImplementation()!;
  const finishers: Array<(answer: Response) => void> = [];
  let posted = 0;
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url === "/v1/videos" && init?.method === "POST") {
      return tryJson({ object: "video", id: `video_mj_${++posted}`, status: "completed" });
    }
    if (url.endsWith("/content")) {
      return new Promise<Response>((resolve) => finishers.push(resolve));
    }
    return serve(url, init);
  });
  await pressRun();
  await waitFor(() => expect(finishers).toHaveLength(1));
  await pressRun();
  await waitFor(() => expect(finishers).toHaveLength(2));
  await act(async () => finishers[0](tryJson({ error: { message: "late" } }, 502)));
  expect(screen.queryByRole("button", { name: "Load it again" })).not.toBeInTheDocument();
  await act(async () => finishers[1](tryJson({ data: [{ url: "/clips/current.mp4", kind: "video" }] })));
  expect(await screen.findByRole("link", { name: "Download video" })).toHaveAttribute("href", "/clips/current.mp4");
});

test("a Run that is refused for a missing field leaves Load it again working", async () => {
  serveWorkflowJob(() => ({ status: "completed" }), undefined, [{ name: "style", type: "string", required: true }]);
  const serve = fetchMock.getMockImplementation()!;
  let down = true;
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) =>
    down && url.endsWith("/content") ? tryJson({ error: { message: "x" } }, 502) : serve(url, init));
  const posts = () => fetchMock.mock.calls.filter(([url, init]) => url === "/v1/videos" && init?.method === "POST");
  await waitFor(() => expect(document.getElementById("workflow-input-style")).not.toBeNull());
  const style = (value: string) =>
    fireEvent.change(document.getElementById("workflow-input-style")!, { target: { value } });
  style("film");
  await pressRun();
  expect(await screen.findByRole("button", { name: "Load it again" })).toBeVisible();
  expect(posts()).toHaveLength(1);
  style("");
  await pressRun();
  await waitFor(() => expect(document.getElementById("workflow-input-style")).toHaveAttribute("aria-invalid", "true"));
  expect(posts()).toHaveLength(1);
  down = false;
  fireEvent.click(screen.getByRole("button", { name: "Load it again" }));
  expect(await screen.findByRole("link", { name: "Download video" })).toHaveAttribute("href", "/clips/made.mp4");
});

test("a video that failed gives the reason, and Try again sends the same request", async () => {
  let look = 0;
  const seen = serveWorkflowJob(() => look++ % 2 === 0
    ? { status: "queued" }
    : { status: "failed", error: { message: "The photo is too small." } }, "alice");
  mocks.dismissFailures.mockReset().mockResolvedValue({ dismissed: ["mj_1"] });
  await pressRun();
  expect(await screen.findByText("The photo is too small.")).toBeVisible();
  expect(mocks.dismissFailures).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(seen.filter((call) => call.startsWith("POST"))).toHaveLength(2));
  // The failure is dealt with, so Home does not show it either.
  await waitFor(() => expect(mocks.dismissFailures).toHaveBeenCalledWith(["mj_1"]));
});

test.each([false, true])("accepted work is remembered for Home and the Library; words not to be kept (%s) are not", async (forgotten) => {
  sessionStorage.setItem("azizam.try.forget", forgotten ? "1" : "0");
  // Words are kept only when the person's settings could be read and say so.
  mocks.promptMemory.mockResolvedValue({ prompt_memory: {
    remember: true, retention: "7_days", effective_remember: true, effective_retention: "7_days",
    household: { default_remember: true, never_keep: false, retention_cap: "1_year" },
  } });
  serveWorkflowJob(() => ({ status: "queued" }), "alice");
  await writeWorkflowPrompt("A red fox");
  await pressRun();
  expect(await screen.findByText(/Waiting its turn/)).toBeVisible();
  // The person's own list of jobs has the id without the video route's prefix.
  expect(readSent("alice", "mj_1")).toEqual(forgotten
    ? { jobId: "mj_1", tab: "workflow", model: "wf-clip", kind: "video", prompt: "", forgotten: true }
    : { jobId: "mj_1", tab: "workflow", model: "wf-clip", kind: "video", prompt: "A red fox", values: { prompt: "A red fox" } });
  sessionStorage.clear();
  mocks.promptMemory.mockResolvedValue({ prompt_memory: null });
});

function serveSong(submit: () => Response) {
  mocks.params = new URLSearchParams("capability=workflow");
  const sent: Array<{ url: string; key: string | null; body: unknown }> = [];
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url === "/me/api/models/catalog?for=try") return response(models);
    if (url === "/me/api/workflows") return response({ workflows: [{
      id: "wf-song", title: "Song maker", capability: "music", typical_seconds: 30,
      inputs: [{ name: "prompt", type: "string" }],
      outputs: [{ kind: "audio" }],
      example_request: { path: "/v1/audio/generate", body: { model: "tune", prompt: "Gentle piano" } },
    }] });
    if (init?.method === "POST") {
      sent.push({ url, key: new Headers(init.headers).get("idempotency-key"), body: JSON.parse(String(init.body)) });
      return submit();
    }
    if (url.endsWith("/content")) return tryJson({ object: "audio.generation", data: [{ asset_id: "aud_1", media_type: "audio/wav", url: "/songs/made.wav" }] });
    if (url === "/gateway/v1/media/jobs/mj_song") return tryJson({ object: "media.job", id: "mj_song", status: "succeeded" });
    return tryJson({}, 404);
  });
  render(
    <QueryClientProvider client={new QueryClient()}><TryPage /></QueryClientProvider>,
  );
  return sent;
}

test("a song is kept work: its job is followed and the song appears by itself", async () => {
  const sent = serveSong(() => tryJson({ object: "media.job", id: "mj_song", job_id: "mj_song", status: "queued" }, 202));
  await writeWorkflowPrompt("Gentle piano");
  await pressRun();
  expect(await screen.findByRole("heading", { name: "Your song" })).toBeVisible();
  // The player holds a second link, for browsers that cannot play it.
  const links = await screen.findAllByRole("link", { name: "Download audio" });
  expect(links.find((link) => link.hasAttribute("download"))).toHaveAttribute("href", "/songs/made.wav");
  expect(sent).toEqual([{
    url: "/gateway/v1/media/jobs",
    key: expect.stringMatching(/^try-/),
    body: { intent: "audio.generate", request: { model: "tune", prompt: "Gentle piano" } },
  }]);
});

test("a song whose connection drops is asked for again with the same key, then says where to look", async () => {
  const sent = serveSong(() => { throw new TypeError("Failed to fetch"); });
  await pressRun();
  expect(await screen.findByRole("heading", { name: "The connection dropped" })).toBeVisible();
  expect(screen.getByText("Look in your Library in a minute. If it isn’t there, try again.")).toBeVisible();
  expect(screen.getByRole("link", { name: "Open Library" })).toBeVisible();
  expect(sent).toHaveLength(2);
  expect(sent[1].key).toBe(sent[0].key);
});

test("a long completed chat keeps every character including the tail", async () => {
  const answer = "BEGIN\n" + "Long answer detail ".repeat(4000) + "\nEND-OF-ANSWER";
  serveTryRun({ choices: [{ message: { content: answer }, finish_reason: "stop" }] });
  const view = render(<TryPage />);
  await pressRun();
  await screen.findByRole("heading", { name: "Chat result" });
  const output = view.container.querySelector("section[aria-live] pre");
  expect(output?.textContent).toBe(answer);
  expect(screen.queryByRole("heading", { name: "Reply cut off" })).toBeNull();
});

function serveImageRun(reply: (url: string) => Response) {
  mocks.params = new URLSearchParams("capability=image");
  fetchMock.mockImplementation(async (url: string) => {
    if (url === "/me/api/models/catalog?for=try") return response({
      aliases: [], models: [{ id: "picture-a", name: "Picture model", capability: "image" }],
    });
    if (url === "/me/api/workflows") return response(workflows);
    return reply(url);
  });
}

test.each([
  ["url", { url: "/pictures/result.webp" }, "/pictures/result.webp"],
  ["base64", { b64_json: "cGljdHVyZQ==" }, "data:image/png;base64,cGljdHVyZQ=="],
])("image %s result shows bounded preview, download, model and run time", async (_kind, item, url) => {
  serveImageRun((path) => path.endsWith("/content")
    ? tryJson({ data: [item] })
    : tryJson({ object: "media.job", id: "picture-job", status: "completed" }));
  render(<TryPage />);
  await pressRun();
  const preview = await screen.findByRole("img", { name: "Generated result" });
  expect(preview).toHaveAttribute("src", url);
  expect(preview).toHaveClass("max-h-96", "object-contain");
  expect(preview.parentElement?.parentElement).toHaveClass("max-w-2xl");
  const download = screen.getByRole("link", { name: "Download picture" });
  expect(download).toHaveAttribute("href", url);
  expect(download).toHaveAttribute("download", "generated-picture");
  expect(screen.getByText("Run time").nextElementSibling?.textContent).toMatch(/^\d+ ms$/);
  expect(screen.getByText("Model", { selector: "dt" }).nextElementSibling).toHaveTextContent("Picture model");
  fireEvent.error(preview);
  expect(screen.getByText("The picture couldn’t be loaded.")).toBeVisible();
  expect(download).toBeVisible();
});

test.each(["http", "job"])("image %s failure uses plain recovery copy", async (kind) => {
  serveImageRun(() => kind === "http"
    ? tryJson({ error: { message: "upstream_trace_internal_failure" } }, 500)
    : tryJson({ object: "media.job", id: "picture-job", status: "failed" }));
  render(<TryPage />);
  await pressRun();
  expect(await screen.findByText("Something went wrong and we don’t know what. Your words are still here. Try again.")).toBeVisible();
  expect(screen.getByRole("heading", { name: "We couldn’t make this" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
  expect(screen.queryByRole("link", { name: "Download picture" })).toBeNull();
  expect(screen.queryByRole("heading", { name: "Image result" })).toBeNull();
  expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
});

test("a failed picture gives the reason from the person's own jobs, never the engine's text", async () => {
  let submitted = 0;
  serveImageRun((url) => {
    if (url === "/me/api/jobs/mj_1") return tryJson({ job: { job_id: "mj_1", intent: "image.generate", status: "failed", error: "There was not enough room to make this picture. Try again in a minute." } });
    if (url.endsWith("/image-generations")) submitted += 1;
    return tryJson({ object: "media.job", id: "mj_1", status: "failed", error: "media job executor error: sampler_node" });
  });
  mocks.dismissFailures.mockReset().mockResolvedValue({ dismissed: ["mj_1"] });
  render(
    <ViewerContext.Provider value={{ authenticated: true, id: "alice", name: "", email: null, role: "member", admin: false }}>
      <TryPage />
    </ViewerContext.Provider>,
  );
  await pressRun();
  expect(await screen.findByText("There was not enough room to make this picture. Try again in a minute.")).toBeVisible();
  expect(mocks.dismissFailures).not.toHaveBeenCalled();
  expect(screen.queryByText(/sampler_node/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(submitted).toBe(2));
  await waitFor(() => expect(mocks.dismissFailures).toHaveBeenCalledWith(["mj_1"]));
});

test("image blocked by a plan keeps its explanation and offers another run", async () => {
  const reason = "Your Starter plan does not include this model. Choose a model on your plan.";
  serveImageRun(() => tryJson({ error: { message: reason, details: { layer: "account" } } }, 403));
  render(<TryPage />);
  await pressRun();
  expect(await screen.findByText(reason)).toBeVisible();
  expect(screen.getByRole("heading", { name: "We couldn’t make this" })).toBeVisible();
  // The same request would be refused again.
  expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  expect(screen.getByRole("button", { name: "Edit and run again" })).toBeVisible();
  expect(screen.queryByRole("link", { name: "Download picture" })).toBeNull();
  expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
});

test("chat length limit retains the partial reply and marks it as cut", async () => {
  serveTryRun({ choices: [{ message: { content: "Visible partial reply" }, finish_reason: "length" }] });
  render(<TryPage />);
  await pressRun();
  expect(await screen.findByText("Visible partial reply")).toBeVisible();
  expect(screen.getByText("This answer stopped early because it reached its length limit.")).toBeVisible();
  expect(screen.queryByText("The gateway returned no reply.")).toBeNull();
});

test.each(["", "   \n\t"])("empty chat prompt %j is refused with a clear message before a request", async (prompt) => {
  serveTryRun({ choices: [{ message: { content: "Should not run" } }] });
  render(<TryPage />);
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  fireEvent.change(screen.getByRole("textbox", { name: "Prompt" }), { target: { value: prompt } });
  // Run as a person would with the box empty: no example is filled in for them.
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  expect(await screen.findByText("Enter a prompt before running chat.")).toBeVisible();
  expect(mocks.tryKey).not.toHaveBeenCalled();
  expect(fetchMock.mock.calls.filter(([url]) => url === "/openai/v1/chat/completions")).toHaveLength(0);
});

test("chat network drop offers an explicit retry without automatically repeating the request", async () => {
  let attempts = 0;
  serveChat(() => {
    if (++attempts === 1) throw new TypeError("Failed to fetch");
    return chatReply({ choices: [{ message: { content: "Recovered reply" }, finish_reason: "stop" }] });
  });
  render(<TryPage />);
  const prompt = screen.getByRole("textbox", { name: "Prompt" });
  fireEvent.change(prompt, { target: { value: "Keep my question" } });
  await pressRun();
  expect(await screen.findByRole("heading", { name: "The connection dropped" })).toBeVisible();
  expect(screen.getByText("The answer did not come back. Edit and run again when you are back online.")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Edit and run again" }));
  expect(prompt).toHaveFocus();
  expect(prompt).toHaveValue("Keep my question");
  expect(attempts).toBe(1);
  await pressRun();
  expect(await screen.findByText("Recovered reply")).toBeVisible();
  expect(attempts).toBe(2);
  expect(screen.queryByRole("heading", { name: "The connection dropped" })).toBeNull();
});

test("a link that names a workflow this list lacks says so, and selects none", async () => {
  mocks.params = new URLSearchParams("workflow=missing-workflow");
  fetchMock.mockImplementation(async (url: string) =>
    response(
      url.includes("workflows")
        ? {
            workflows: [
              { id: "wf-a", title: "Working workflow", inputs: [], outputs: [] },
              { id: "wf-b", title: "Other workflow", inputs: [], outputs: [] },
            ],
          }
        : models,
    ),
  );
  render(<TryPage />);
  expect(await screen.findByText("That workflow is not available here.")).toBeVisible();
  const select = screen.getByRole("combobox", { name: "Model" });
  expect(select).not.toHaveTextContent("Working workflow");
  expect(select).not.toHaveTextContent("Other workflow");
});


test("keeps the complete capabilityTryHelp map byte-identical", async () => {
  const { capabilityTryHelp } = await import("@/lib/capability-words");
  expect(capabilityTryHelp).toEqual({
    "chat": "Send a message and get a reply.",
    "image": "Describe the picture you want to make.",
    "speech": "Enter text to hear it spoken aloud.",
    "transcribe": "Upload a recording or record your voice to get the words as text.",
    "decide": "Provide information to help pick one of the options.",
    "embed": "Turn text into numbers that search tools can use.",
    "mesh": "Turn a picture into a 3D model you can turn around and download."
  });
});

test("an embedding result shows its count, a short preview, and copy and download, not summary statistics", async () => {
  mocks.params = new URLSearchParams("capability=embed");
  fetchMock.mockImplementation(async (url: string) => {
    if (url.includes("workflows")) return response({ workflows: [] });
    if (url.endsWith("/embeddings"))
      return tryJson({ model: "embed-a", data: [{ embedding: [0.1, -0.2, 0.4] }] });
    return response({
      aliases: [],
      models: [{ id: "embed-a", name: "Embed A", capabilities: ["embeddings"] }],
    });
  });
  render(<TryPage />);
  await takeExampleIfEmpty();
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  expect(await screen.findByText("Numbers per input")).toBeVisible();
  expect(screen.getAllByRole("heading", { name: "Embedding" })).toHaveLength(1);
  expect(screen.getByText("0.1000, -0.2000, 0.4000")).toBeVisible();
  const panel = within(screen.getByText(/Apps compare these numbers/).closest("section")!);
  expect(panel.getByRole("button", { name: "Copy" })).toBeVisible();
  expect(panel.getByRole("button", { name: "Download" })).toBeVisible();
  expect(screen.queryByText("Mean")).toBeNull();
});

test("models discovery uses the Try App scope", async () => {
  render(<TryPage />);
  await waitFor(() => expect(fetchMock.mock.calls.some(([url]) =>
    url === "/me/api/models/catalog?for=try",
  )).toBe(true));
});

test.each(["text", "image"])("catalog data adds a picture intent and its %s input eligibility", async (input) => {
  mocks.params = new URLSearchParams("capability=image");
  fetchMock.mockImplementation(async (url: string) => response(url.includes("workflows") ? workflows : {
    aliases: [], capability_presentations: { tabs: { "custom.paint": "image" }, category_choices: [], text_image_intents: ["custom.paint"], text_image_task: "custom-task" },
    models: [{ id: "custom-model", title: "Custom painter", task: "custom-task", capabilities: [{ intent: "custom.paint", input_modalities: [input] }] }],
  }));
  render(<TryPage />);
  if (input === "text") {
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    expect(screen.getAllByText("Custom painter")[0]).toBeVisible();
  } else {
    expect(await screen.findByText("No picture models are available. Ask the owner.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
  }
});
