import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ModelsClient from "./models-client";
import { ViewerContext, type Viewer } from "@/components/shell/session";
import { accountApi } from "@/lib/account-api";
import { productApi, type CatalogRow, type ModelsCatalog } from "@/lib/product-api";
import { FILE_MISSING_NOTE, MEMBER_SETUP_NOTE } from "@/lib/workflow-availability";

vi.mock("@/lib/product-api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/product-api")>();
  return {
    ...actual,
    productApi: {
      ...actual.productApi,
      models: vi.fn(),
    },
  };
});

vi.mock("@/lib/account-api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/account-api")>();
  return {
    ...actual,
    accountApi: { ...actual.accountApi, discovery: vi.fn() },
  };
});

const GATEWAY = "https://gateway.example.test/openai/v1";

const member: Viewer = {
  authenticated: true,
  name: "Member",
  email: "member@example.test",
  role: "member",
  admin: false,
};

const owner: Viewer = { ...member, name: "Owner", email: "owner@example.test", role: "owner", admin: true };

function row(overrides: Partial<CatalogRow> = {}): CatalogRow {
  return {
    id: "chat",
    object: "model_catalog.alias",
    display_name: "chat",
    name: "chat",
    alias: true,
    operations: ["chat"],
    resolves_to: { chat: "demo-chat" },
    description: "Chat through your configured model.",
    capabilities: [
      {
        capability: "chat",
        intent: "chat.completions",
        label: "Chat",
        input_modalities: ["text"],
        output_modalities: ["text"],
        streaming: true,
        available: true,
      },
    ],
    provider: null,
    engine_label: "Household chat",
    locality: "local",
    cost: { kind: "free", price: null },
    timing: { typical_seconds: null, source: null },
    availability: {
      available: true,
      status: "ready",
      reason: "Recent request succeeded.",
      measured: true,
      enabled: true,
      configured: true,
      up: true,
      idle_startable: false,
      evidence: { source: "request", observed_at_s: 1800000000 },
    },
    io: { input: ["text"], output: ["text"] },
    examples: [],
    recent_receipts: [],
    use: {
      model: "chat",
      path: "/v1/chat/completions",
      curl: null,
      python: { path: "/v1/chat/completions", model: "chat" },
      javascript: { path: "/v1/chat/completions", model: "chat" },
    },
    ...overrides,
  };
}

/** An exact model, not an alias. */
function exact(id: string, overrides: Partial<CatalogRow> = {}): CatalogRow {
  return row({ id, alias: false, object: "model_catalog.model", ...overrides });
}

/** A row of another task, classified the way the server does. */
function task(
  id: string,
  capability: string,
  overrides: Partial<CatalogRow> = {},
): CatalogRow {
  return row({
    id,
    capability,
    capabilities: [{ ...row().capabilities[0], capability }],
    ...overrides,
  });
}

function catalog(
  aliases: CatalogRow[],
  models: CatalogRow[] = [],
): ModelsCatalog {
  return {
    schema_version: 1,
    object: "models.catalog",
    aliases,
    models,
    counts: {
      aliases: aliases.length,
      models: models.length,
      capabilities: [...aliases, ...models].flatMap(
        (entry) => entry.capabilities,
      ).length,
    },
  };
}

function renderModels(snapshot: ModelsCatalog, viewer: Viewer = member) {
  vi.mocked(productApi.models).mockResolvedValue(snapshot);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <ViewerContext.Provider value={viewer}>
      <QueryClientProvider client={client}>
        <ModelsClient />
      </QueryClientProvider>
    </ViewerContext.Provider>,
  );
  return client;
}


const unavailable = (id: string, overrides: Partial<CatalogRow> = {}) => row({
  id, availability: { ...row().availability, status: "unavailable", available: false }, ...overrides,
});
const toggle = () => screen.getByRole("switch", { name: "Show unavailable" });
const ids = () => [...screen.getByRole("region", { name: "Model names by task" }).querySelectorAll("li")]
  .map((li) => li.dataset.model);
let previousUrl: string;
beforeEach(() => {
  previousUrl = window.location.href;
  window.history.replaceState(null, "", "/models");
  vi.mocked(productApi.models).mockReset();
  vi.mocked(accountApi.discovery).mockReset();
  vi.mocked(accountApi.discovery).mockResolvedValue({
    recipes: { openai: { canonical_base_url: GATEWAY } },
  });
  Element.prototype.hasPointerCapture ??= () => false;
  Element.prototype.releasePointerCapture ??= () => {};
  Element.prototype.scrollIntoView ??= () => {};
});
afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", previousUrl);
});

describe("Show unavailable", () => {
  it("offers the existing availability switch action beside a section with only hidden matches", async () => {
    renderModels(catalog([unavailable("down", { capability: "image" }), row({ id: "up" })]));
    await screen.findByRole("button", { name: "up" });
    const section = screen.getByRole("region", { name: /^Images/ });
    fireEvent.click(within(section).getByRole("button", { name: "Show unavailable" }));
    expect(toggle()).toBeChecked();
    expect(within(section).getByRole("button", { name: "down" })).toBeVisible();
    expect(within(section).getByRole("heading", { name: /^Images/ })).toHaveFocus();
    expect(window.location.search).toBe("?unavailable=1");
  });

  it("hides unavailable chat models by default and counts them in their section", async () => {
    renderModels(catalog([unavailable("down"), row({ id: "up" })]));
    await screen.findByRole("button", { name: "up" });
    expect(toggle()).not.toBeChecked();
    expect(screen.queryByRole("button", { name: "down" })).toBeNull();
    const section = screen.getByRole("region", { name: /^Chat/ });
    expect(within(section).getByText("1 unavailable hidden")).toBeVisible();
    expect(screen.getByText("1 of 2 model names.")).toBeVisible();
  });

  it("keeps a model the owner took out of use in the list, with the owner's reason", async () => {
    const message = "The owner has kept this out of use since 9:40 PM: Training a voice.";
    renderModels(catalog([
      unavailable("held", { availability: { ...row().availability, status: "unavailable", available: false, reason_code: "unavailable_held", message } }),
      unavailable("down"), row({ id: "up" }),
    ]));
    await screen.findByRole("button", { name: "up" });
    expect(ids()).toEqual(["up", "held"]);
    fireEvent.click(screen.getByRole("button", { name: "held" }));
    const sheet = await screen.findByRole("dialog");
    expect(within(sheet).getByText("Off for now")).toBeVisible();
    expect(within(sheet).getByText(message)).toBeVisible();
  });

  it("shows unavailable models last and preserves rank order inside each partition", async () => {
    renderModels(catalog([
      unavailable("down", { recommended: true }),
      row({ id: "up" }), row({ id: "recommended", recommended: true }),
      unavailable("down-secondary", { secondary_profile: true }),
    ], [exact("up-exact")]));
    await screen.findByRole("button", { name: "up" });
    const before = window.location.href;
    fireEvent.click(toggle());
    expect(toggle()).toBeChecked();
    expect(window.location.search).toBe("?unavailable=1");
    expect(ids()).toEqual(["recommended", "up", "up-exact", "down", "down-secondary"]);
    expect(screen.queryByText(/unavailable hidden/)).toBeNull();
    fireEvent.click(toggle());
    expect(ids()).toEqual(["recommended", "up", "up-exact"]);
    expect(screen.getByText("2 unavailable hidden")).toBeVisible();
    // Turning it off takes out its own option and leaves no empty query.
    expect(window.location.search).toBe("");
    expect(window.location.href).toBe(before);
  });

  it("reads unavailable=1 with capability once without rewriting the address, and turning it off removes only that option", async () => {
    window.history.replaceState(null, "", "?unavailable=1&capability=chat");
    const before = window.location.href;
    renderModels(catalog([unavailable("down"), row({ id: "up" }), task("draw", "image")]));
    await screen.findByRole("button", { name: "down" });
    expect(toggle()).toBeChecked();
    expect(window.location.href).toBe(before);
    expect(ids()).toEqual(["up", "down"]);
    expect(screen.queryByRole("button", { name: "draw" })).toBeNull();
    fireEvent.click(toggle());
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "up" } });
    expect(toggle()).not.toBeChecked();
    expect(window.location.search).toBe("?capability=chat");
    expect(window.location.pathname).toBe(new URL(before).pathname);
  });

  it("keeps a hidden-only task section discoverable and excludes only unavailable", async () => {
    renderModels(catalog([
      unavailable("down", { capability: "image" }),
      row({ id: "degraded", availability: { ...row().availability, status: "degraded", available: false } }),
      row({ id: "unknown", availability: { ...row().availability, status: "unknown", available: false } }),
    ]));
    await screen.findByRole("button", { name: "degraded" });
    expect(ids()).toEqual(["degraded", "unknown"]);
    expect(within(screen.getByRole("region", { name: /^Images/ })).getByText("1 unavailable hidden")).toBeVisible();
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "down" } });
    expect(screen.getByText("1 unavailable hidden")).toBeVisible();
    expect(screen.getByText("1 matching model is unavailable and hidden. Turn on Show unavailable to see it.")).toHaveAttribute("role", "status");
    fireEvent.click(toggle());
    expect(ids()).toEqual(["down"]);
  });

  it("applies search, task and price filters and counts facets in both switch states", async () => {
    const user = userEvent.setup();
    renderModels(catalog([
      row({ id: "chat-free" }),
      unavailable("chat-paid", { locality: "remote", cost: { kind: "paid", price: "$1" } }),
      task("draw", "image", { locality: "remote", cost: { kind: "paid", price: "$1" } }),
    ]));
    await screen.findByRole("button", { name: "chat-free" });
    for (const show of [false, true]) {
      if (show) await user.click(toggle());
      await user.click(screen.getByRole("combobox", { name: "Task" }));
      await user.click(screen.getByRole("option", { name: `Chat (${show ? 2 : 1})` }));
      await user.click(screen.getByRole("combobox", { name: "Price" }));
      await user.click(screen.getByRole("option", { name: `Paid (${show ? 1 : 0})` }));
      expect(screen.queryByRole("button", { name: "chat-free" })).toBeNull();
      expect(screen.queryByRole("button", { name: "draw" })).toBeNull();
      if (show) expect(screen.getByRole("button", { name: "chat-paid" })).toBeVisible();
      else expect(screen.getByText("1 unavailable hidden")).toBeVisible();
      fireEvent.change(screen.getByRole("searchbox"), { target: { value: "absent" } });
      expect(screen.queryByRole("button", { name: "chat-paid" })).toBeNull();
      await user.click(screen.getByRole("combobox", { name: "Task" }));
      expect(screen.getByRole("option", { name: "All tasks (0)" })).toBeVisible();
      await user.keyboard("{Escape}");
      await user.click(screen.getByRole("button", { name: "Clear filters" }));
    }
  });
});

describe("Missing files", () => {
  /** A picture model that waits on files, as the gateway sends it now: the code, the names and the engine. */
  const needsFiles = () => task("dream-sketch", "image", {
    availability: {
      ...row().availability,
      status: "unavailable",
      available: false,
      reason: "Install what this workflow needs.",
      reason_code: "required_file_missing",
      missing: [{ kind: "model", name: "dreamy-lines-v2.safetensors" }, { kind: "custom_node", name: "SketchTiler" }],
      engine: "picture-box",
    } as CatalogRow["availability"],
  });
  /** The same model from an older gateway: only the code. */
  const shortNeedsFiles = () => task("dream-sketch", "image", {
    availability: { available: false, status: "unavailable", measured: true, reason_code: "required_file_missing" },
  });
  const listed = (id: string) => document.querySelector<HTMLElement>(`li[data-model="${id}"]`)!;
  async function details(id: string) {
    fireEvent.click(await screen.findByRole("button", { name: id }));
    return screen.findByRole("dialog");
  }
  beforeEach(() => window.history.replaceState(null, "", "?unavailable=1"));

  it("names the missing files and links to their engine for an owner", async () => {
    renderModels(catalog([row({ id: "up" }), needsFiles()]), owner);
    await screen.findByRole("button", { name: "dream-sketch" });
    expect(within(listed("dream-sketch")).getAllByText("Missing files").length).toBeGreaterThan(0);
    const sheet = await details("dream-sketch");
    expect(within(sheet).getByText("Missing files")).toBeVisible();
    expect(within(sheet).queryByText("Unavailable")).toBeNull();
    expect(within(sheet).getByText("1 add-on node and 1 model file are missing. Add-on node: SketchTiler. Model file: dreamy-lines-v2.safetensors.")).toBeVisible();
    expect(within(sheet).getByRole("link", { name: "Open Engines" })).toHaveAttribute("href", "/engines?service=picture-box");
    expect(within(sheet).queryByRole("link", { name: "Check status" })).toBeNull();
  });

  it("gives plain missing-file help without a file or engine name when the details carry only the code", async () => {
    renderModels(catalog([row({ id: "up" }), shortNeedsFiles()]), owner);
    const sheet = await details("dream-sketch");
    expect(within(sheet).getByText("Missing files")).toBeVisible();
    expect(within(sheet).getByText(FILE_MISSING_NOTE)).toBeVisible();
    expect(within(sheet).queryByRole("link", { name: /Engines|status/i })).toBeNull();
  });

  it.each([["complete", needsFiles], ["short", shortNeedsFiles]])(
    "gives a viewer who does not manage engines the general help (%s details)",
    async (_, fixture) => {
      renderModels(catalog([row({ id: "up" }), fixture()]));
      const sheet = await details("dream-sketch");
      expect(within(sheet).getByText("Missing files")).toBeVisible();
      expect(within(sheet).getByText(MEMBER_SETUP_NOTE)).toBeVisible();
      expect(within(sheet).queryByText(/dreamy-lines|SketchTiler|picture-box/)).toBeNull();
      expect(within(sheet).queryByRole("link", { name: /Engines|status/i })).toBeNull();
    },
  );

  it("leaves the switch, the counts and other unavailable models as they were", async () => {
    window.history.replaceState(null, "", "/models");
    renderModels(catalog([row({ id: "up" }), needsFiles(), unavailable("down", { capability: "image" })]));
    await screen.findByRole("button", { name: "up" });
    expect(screen.queryByRole("button", { name: "dream-sketch" })).toBeNull();
    expect(within(screen.getByRole("region", { name: /^Images/ })).getByText("2 unavailable hidden")).toBeVisible();
    fireEvent.click(toggle());
    expect(ids()).toEqual(expect.arrayContaining(["up", "dream-sketch", "down"]));
    expect(within(listed("down")).getAllByText("Unavailable").length).toBeGreaterThan(0);
    expect(within(listed("down")).queryByText("Missing files")).toBeNull();
    const sheet = await details("down");
    expect(within(sheet).getByRole("link", { name: "Check status" })).toHaveAttribute("href", "/status/");
  });
});

describe("Show unavailable in the address", () => {
  const chat = () => catalog([unavailable("down"), row({ id: "up" })]);

  // Fails without the replaceState call in changeShowUnavailable (models-client.tsx).
  it("writes the header switch into the address in place, so a remount shows the same rows until it is turned off", async () => {
    renderModels(chat());
    await screen.findByRole("button", { name: "up" });
    const steps = window.history.length;
    fireEvent.click(toggle());
    expect(window.location.search).toBe("?unavailable=1");
    expect(window.history.length).toBe(steps);
    cleanup();
    renderModels(chat());
    await screen.findByRole("button", { name: "down" });
    expect(toggle()).toBeChecked();
    expect(ids()).toEqual(["up", "down"]);
    fireEvent.click(toggle());
    expect(window.location.search).toBe("");
    expect(window.history.length).toBe(steps);
    cleanup();
    renderModels(chat());
    await screen.findByRole("button", { name: "up" });
    expect(toggle()).not.toBeChecked();
    expect(screen.queryByRole("button", { name: "down" })).toBeNull();
  });

  // Fails without onShowUnavailable={() => changeShowUnavailable(true)} (models-client.tsx).
  it("keeps the section button's choice in the address, on the header switch and after a remount", async () => {
    const snapshot = catalog([unavailable("down", { capability: "image" }), row({ id: "up" })]);
    renderModels(snapshot);
    await screen.findByRole("button", { name: "up" });
    const steps = window.history.length;
    const section = screen.getByRole("region", { name: /^Images/ });
    fireEvent.click(within(section).getByRole("button", { name: "Show unavailable" }));
    expect(within(section).getByRole("heading", { name: /^Images/ })).toHaveFocus();
    expect(toggle()).toBeChecked();
    expect(window.location.search).toBe("?unavailable=1");
    expect(window.history.length).toBe(steps);
    cleanup();
    renderModels(snapshot);
    await screen.findByRole("button", { name: "down" });
    const images = screen.getByRole("region", { name: /^Images/ });
    expect(within(images).getByRole("button", { name: "down" })).toBeVisible();
    expect(within(images).queryByRole("button", { name: "Show unavailable" })).toBeNull();
    expect(toggle()).toBeChecked();
  });

  // Fails without the filter in withUnavailableOption that keeps the other query parts,
  // or without ${hash} in changeShowUnavailable (models-client.tsx).
  it("keeps an open model, the task filter, other parameters and the fragment when the switch changes the address", async () => {
    const user = userEvent.setup();
    const snapshot = catalog([unavailable("down"), row({ id: "up" }), task("draw", "image")]);
    window.history.replaceState(null, "", "/models?capability=chat&model=up&note=a+b%2Fc#pick");
    const before = window.location.href;
    renderModels(snapshot);
    const sheet = await screen.findByRole("dialog");
    expect(within(sheet).getByRole("heading", { name: "up" })).toBeVisible();
    expect(window.location.href).toBe(before);
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("combobox", { name: "Task" })).toHaveTextContent(/^Chat/);
    fireEvent.click(toggle());
    expect(window.location.search).toBe("?capability=chat&model=up&note=a+b%2Fc&unavailable=1");
    expect(window.location.hash).toBe("#pick");
    expect(ids()).toEqual(["up", "down"]);
    cleanup();
    renderModels(snapshot);
    await screen.findByRole("dialog");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(toggle()).toBeChecked();
    expect(screen.getByRole("combobox", { name: "Task" })).toHaveTextContent(/^Chat/);
    expect(ids()).toEqual(["up", "down"]);
    fireEvent.click(toggle());
    expect(window.location.search).toBe("?capability=chat&model=up&note=a+b%2Fc");
    expect(window.location.hash).toBe("#pick");
    expect(ids()).toEqual(["up"]);
  });

  // Fails without the replaceState call in changeShowUnavailable (the address would still say
  // unavailable=1), and without the existing appliedDeepLink check (the opening task filter comes back).
  it("does not put the opening view back over a person's choices when a slower catalog answer arrives", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", "/models?unavailable=1&capability=chat");
    const snapshot = catalog([unavailable("down"), row({ id: "up" }), task("draw", "image")]);
    let first!: (value: ModelsCatalog) => void;
    vi.mocked(productApi.models).mockReturnValueOnce(new Promise<ModelsCatalog>((resolve) => { first = resolve; }));
    const client = renderModels(snapshot);
    expect(await screen.findByRole("status", { name: "Loading models" })).toBeInTheDocument();
    await act(async () => first(snapshot));
    await screen.findByRole("button", { name: "down" });
    expect(toggle()).toBeChecked();
    expect(screen.queryByRole("button", { name: "draw" })).toBeNull();
    let later!: (value: ModelsCatalog) => void;
    vi.mocked(productApi.models).mockReturnValueOnce(new Promise<ModelsCatalog>((resolve) => { later = resolve; }));
    const refetch = client.refetchQueries({ queryKey: ["models", "catalog"] });
    await user.click(screen.getByRole("combobox", { name: "Task" }));
    await user.click(screen.getByRole("option", { name: /^All tasks/ }));
    fireEvent.click(toggle());
    expect(window.location.search).toBe("?capability=chat");
    await act(async () => {
      later(catalog([unavailable("down"), row({ id: "up" }), task("draw", "image"), row({ id: "new" })]));
      await refetch;
    });
    await screen.findByRole("button", { name: "new" });
    expect(toggle()).not.toBeChecked();
    expect(screen.getByRole("button", { name: "draw" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "down" })).toBeNull();
    expect(window.location.search).toBe("?capability=chat");
  });
});
