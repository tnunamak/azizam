import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ViewerContext, type Viewer } from "@/components/shell/session";
import { ApiError } from "@/lib/api";
import type { CatalogRow } from "@/lib/product-api";
import { BackupModels } from "./backup-models";
import { choices, decisionModels, effortsFor, errorCopy, listsFrom, nameIssue, plansPath, pointer, sectionPath, usePath, validPercent, validWait, type BackupUse } from "./backup-models-data";

const { request, countRequest } = vi.hoisted(() => ({ request: vi.fn(), countRequest: vi.fn() }));
vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  // The answer counts have their own mock, so the tests of saving can queue the settings replies in order.
  adminFetch: (path: string, ...rest: unknown[]) => (path === usePath ? countRequest()
    : path === plansPath ? Promise.resolve({ subscriptions: [] }) : request(path, ...rest)),
}));

const owner: Viewer = { authenticated: true, name: "Owner", email: "owner@example.test", role: "owner", admin: true };
const row = (id: string, overrides: Partial<CatalogRow> = {}): CatalogRow => ({
  id, object: "model_catalog.model", display_name: id, name: id, alias: false, operations: ["chat"],
  resolves_to: { chat: id }, description: "", capability: "chat", capabilities: [], provider: null,
  engine_label: "Studio", locality: "local", cost: { kind: "free", price: null },
  timing: { typical_seconds: null, source: null },
  availability: { available: true, status: "ready", reason: "", measured: true, enabled: true, configured: true, up: true, idle_startable: false, evidence: { source: "request", observed_at_s: 1800000000 } },
  io: { input: ["text"], output: ["text"] }, examples: [], recent_receipts: [],
  use: { model: id, path: "/v1/chat/completions", curl: null, python: { path: "/v1/chat/completions", model: id }, javascript: { path: "/v1/chat/completions", model: id } },
  ...overrides,
});
const rows = [
  row("local-a"),
  row("plan-b", { locality: "remote", cost: { kind: "included", price: null, plan_label: "Studio plan" } }),
  row("other-c"),
  row("picture", { capability: "image" }),
  row("existing"),
];
const saved = {
  revision: "rev-1",
  effective: { chat: { stable: { existing: ["local-a", { model: "gone", reasoning_effort: "high" }] } } },
  entries: [{ pointer: "/chat/stable/existing", override: { op: "set" } }],
};
const blank = { revision: "rev-0", effective: { chat: { stable: {} } } };
const button = (name: string) => screen.getByRole("button", { name });
const save = () => button("Save");
const mount = (viewer = owner) => {
  const onSaved = vi.fn();
  render(<ViewerContext.Provider value={viewer}><BackupModels rows={rows} onSaved={onSaved} /></ViewerContext.Provider>);
  return onSaved;
};
const editor = () => screen.getByRole("dialog");
async function create(name: string) {
  await waitFor(() => expect(button("Make a list")).toBeEnabled());
  fireEvent.click(button("Make a list"));
  fireEvent.change(within(editor()).getByLabelText("Name apps will use"), { target: { value: name } });
}
async function menu(item: string) {
  await userEvent.click(await screen.findByRole("button", { name: "Actions for existing" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: item }));
}

beforeEach(() => {
  request.mockReset().mockResolvedValue(blank);
  countRequest.mockReset().mockResolvedValue({ names: [] } satisfies BackupUse);
});
afterEach(cleanup);

Element.prototype.scrollIntoView = vi.fn(); // the test page has none, and an open pick-list asks for it

describe("BackupModels", () => {
  it("does not mount owner settings or read them for a member", () => {
    mount({ ...owner, role: "member", admin: false });
    expect(screen.queryByRole("region", { name: "Backup models" })).toBeNull();
    expect(request).not.toHaveBeenCalled();
  });

  it("shows the quiet empty state and disables save until there are two models", async () => {
    mount();
    await waitFor(() => expect(button("Make a list")).toBeEnabled());
    expect(screen.getByText("Give a name to a list of models. When the first cannot answer, the next one does.")).toBeTruthy();
    await create("writing");
    expect(save()).toBeDisabled();
    fireEvent.click(button("Add local-a"));
    expect(save()).toBeDisabled();
    fireEvent.click(button("Add plan-b"));
    expect(save()).toBeEnabled();
  });

  it("says how often each model answered, that none did, or that the counts did not load", async () => {
    request.mockResolvedValue(saved);
    countRequest.mockResolvedValue({ names: [{ name: "existing", answers: 1203, steps: [{ model: "local-a", answers: 1200 }, { model: "gone", answers: 3 }] }] } satisfies BackupUse);
    mount();
    expect(await screen.findByText("Last 7 days: 1,200 answers from local-a, 3 from gone")).toBeVisible();
    cleanup();
    countRequest.mockResolvedValue({ names: [] } satisfies BackupUse);
    mount();
    expect(await screen.findByText("No answers in the last 7 days.")).toBeVisible();
    cleanup();
    countRequest.mockRejectedValue(new Error("down"));
    mount();
    expect(await screen.findByText("Could not load how often each model answered.")).toBeVisible();
    expect(button("Make a list")).toBeEnabled();
  });

  it("shows only eligible choices and saves a plain model plus a plan model object", async () => {
    request.mockResolvedValue(saved);
    const onSaved = mount();
    await create("writing");
    expect(screen.queryByRole("button", { name: "Add picture" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add existing" })).toBeNull();
    fireEvent.click(button("Add local-a"));
    expect(screen.queryByRole("button", { name: "Add local-a" })).toBeNull();
    fireEvent.click(button("Add plan-b"));
    const disclosures = Array.from(editor().querySelectorAll("summary"));
    disclosures.forEach((summary) => fireEvent.click(summary));
    const fields = within(editor()).getAllByLabelText("Stop at");
    expect(fields).toHaveLength(1);
    fireEvent.change(fields[0], { target: { value: "80" } });
    expect(screen.getByText(/the conversation goes to Studio plan/)).toBeTruthy();
    fireEvent.click(save());
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    expect(request).toHaveBeenCalledWith("/admin/api/config/changes", {
      method: "PATCH",
      body: { if_match: { model_aliases: "rev-1" }, items: [
        { section: "model_aliases", pointer: "/chat/stable/writing", op: "set", value: ["local-a", { model: "plan-b", max_plan_use_percent: 80 }] },
      ] },
    });
    expect(await screen.findByText("Saved. Apps can now ask for writing.")).toBeTruthy();
  });

  it("reorders via keyboard buttons and keeps the edit name and unavailable models", async () => {
    request.mockResolvedValue(saved);
    mount();
    await menu("Edit");
    expect(within(editor()).getByLabelText("Name apps will use")).toHaveAttribute("readonly");
    expect(screen.getByText(/not available now/)).toBeTruthy();
    const up = button("Move gone up");
    up.focus();
    await userEvent.keyboard("{Enter}");
    expect(within(editor()).getAllByRole("listitem").slice(0, 2).map((li) => li.textContent?.includes("gone"))).toEqual([true, false]);
    button("Remove local-a").focus();
    await userEvent.keyboard("{Enter}");
    expect(save()).toBeDisabled();
  });

  it("offers the highest effort only for a model whose subscription lists it", () => {
    const plans = { subscriptions: [{ model_details: [{ slug: "deep", efforts: ["low", "max"] }, { slug: "quick", efforts: ["low"] }] }] };
    expect(effortsFor("deep", plans)).toContain("max");
    expect(effortsFor("quick", plans)).toEqual(["low", "medium", "high", "xhigh"]);
    expect(effortsFor("local-a", plans)).not.toContain("max");
    expect(effortsFor("deep", null)).not.toContain("max");
    const local = { locality: "local", reasoning_efforts: ["none", "high"] } as CatalogRow;
    expect(effortsFor("local-a", plans, local)).toEqual(["none", "high"]);
  });

  it("keeps an effort word it does not offer, and one model asked twice", async () => {
    const steps = [{ model: "local-a", reasoning_effort: "minimal" }, { model: "local-a", reasoning_effort: "high" }];
    request.mockResolvedValue({ ...saved, effective: { chat: { stable: { existing: steps } } } });
    mount();
    await menu("Edit");
    expect(within(editor()).getAllByText("local-a")).toHaveLength(2);
    fireEvent.click(save());
    await waitFor(() => expect(request).toHaveBeenCalledWith("/admin/api/config/changes", expect.objectContaining({
      body: expect.objectContaining({ items: [expect.objectContaining({ value: steps })] }),
    })));
  });

  it("writes back a saved field it has no control for", async () => {
    const steps = ["local-a", { model: "gone", cache_life_seconds: 0 }, { model: "plan-b", reasoning_effort: "high", cache_life_seconds: 300 }];
    request.mockResolvedValue({ ...saved, effective: { chat: { stable: { existing: steps } } } });
    mount();
    await menu("Edit");
    fireEvent.click(button("Move plan-b up"));
    fireEvent.click(save());
    await waitFor(() => expect(request).toHaveBeenCalledWith("/admin/api/config/changes", expect.objectContaining({
      body: expect.objectContaining({ items: [expect.objectContaining({ value: [steps[0], steps[2], steps[1]] })] }),
    })));
  });

  it("shows what someone else saved, with its options, when only an option changed", async () => {
    const other = { ...saved, revision: "rev-2", effective: { chat: { stable: { existing: ["local-a", { model: "gone", max_plan_use_percent: 82.5 }] } } } };
    request.mockResolvedValueOnce(saved)
      .mockRejectedValueOnce(new ApiError("revision_mismatch", "Conflict", 412))
      .mockResolvedValue(other);
    mount();
    await menu("Edit");
    fireEvent.click(save());
    expect(await screen.findByText("Saved now: local-a → gone (stops at 82.5%)")).toBeTruthy();
  });

  it("retains a new draft on conflict and retries only on a new click using the fetched revision", async () => {
    request.mockResolvedValueOnce(blank)
      .mockRejectedValueOnce(new ApiError("revision_mismatch", "Conflict", 412))
      .mockResolvedValue({ ...blank, revision: "rev-new" });
    mount();
    await create("conflict");
    fireEvent.click(button("Add local-a"));
    fireEvent.click(button("Add plan-b"));
    fireEvent.click(save());
    expect(await screen.findByRole("alert")).toHaveTextContent("Your list is kept");
    expect(within(editor()).getByLabelText("Name apps will use")).toHaveValue("conflict");
    expect(button("Move plan-b up")).toBeEnabled();
    await waitFor(() => expect(save()).toBeEnabled());
    expect(request).toHaveBeenCalledTimes(3);
    fireEvent.click(save());
    await waitFor(() => expect(request).toHaveBeenNthCalledWith(4, "/admin/api/config/changes", expect.objectContaining({
      body: expect.objectContaining({ if_match: { model_aliases: "rev-new" } }),
    })));
  });

  it("requires confirmation and sends the quoted revision for removal", async () => {
    request.mockResolvedValue(saved);
    mount();
    await menu("Remove");
    expect(screen.getByText("Apps that ask for it will get an error.")).toBeTruthy();
    expect(request).toHaveBeenCalledTimes(1);
    fireEvent.click(button("Remove"));
    await waitFor(() => expect(request).toHaveBeenCalledWith(`${sectionPath}/entries?pointer=%2Fchat%2Fstable%2Fexisting`, {
      method: "DELETE", headers: { "If-Match": '"rev-1"' },
    }));
  });

  const judge = row("cloud/judge", { capability: "decide", operations: ["decisions"], locality: "remote", engine_label: "Cloud", cost: { kind: "paid", price: "$1 a month" } });
  const deciding = {
    revision: "rev-1",
    effective: { chat: saved.effective.chat, decisions: {
      engines: { card: { display_name: "Card decisions" }, processor: { display_name: "Processor decisions" } },
      stable: { existing: [{ model: "card", move_on_after_seconds: 2, later: 1 }, "processor"], quick: ["processor"] } } },
    entries: [{ pointer: "/decisions/stable/existing", override: { op: "set" } }],
  };
  const mountDeciding = () => {
    request.mockResolvedValue(deciding);
    render(<ViewerContext.Provider value={owner}><BackupModels rows={[...rows, judge]} onSaved={vi.fn()} /></ViewerContext.Provider>);
  };
  const sent = (pointerValue: string, value: unknown) => waitFor(() => expect(request).toHaveBeenCalledWith("/admin/api/config/changes", {
    method: "PATCH", body: { if_match: { model_aliases: "rev-1" }, items: [{ section: "model_aliases", pointer: pointerValue, op: "set", value }] } }));

  it("orders a decision list, adds a paid model, and writes back what it has no control for", async () => {
    mountDeciding();
    const list = await screen.findByRole("list", { name: "Decisions lists" });
    expect(within(list).getByText("card (moves on after 2 s) → processor")).toBeVisible();
    await userEvent.click(within(list).getByRole("button", { name: "Actions for existing" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    expect(within(editor()).queryByText("Effort")).toBeNull();
    expect(within(editor()).queryByRole("button", { name: "Add local-a" })).toBeNull();
    expect(screen.queryByText(/Costs money/)).toBeNull();
    fireEvent.click(button("Add cloud/judge"));
    expect(screen.getByText(/Costs money/)).toBeTruthy();
    expect(screen.getByText(/the question goes to Cloud/)).toBeTruthy();
    // A provider that stands before every local model still gets the question.
    fireEvent.click(button("Move cloud/judge up"));
    fireEvent.click(button("Move cloud/judge up"));
    expect(screen.getByText(/the question goes to Cloud/)).toBeTruthy();
    fireEvent.click(button("Move cloud/judge down"));
    fireEvent.click(button("Move cloud/judge down"));
    fireEvent.click(button("Move processor up"));
    editor().querySelectorAll("summary").forEach((summary) => fireEvent.click(summary));
    const waits = within(editor()).getAllByLabelText("Move on after");
    expect(waits.map((field) => (field as HTMLInputElement).value)).toEqual(["", "2"]);
    fireEvent.change(waits[0], { target: { value: "601" } });
    expect(save()).toBeDisabled();
    fireEvent.change(waits[0], { target: { value: "0.5" } });
    fireEvent.click(save());
    await sent("/decisions/stable/existing", [{ model: "processor", move_on_after_seconds: 0.5 }, { model: "card", move_on_after_seconds: 2, later: 1 }, "cloud/judge"]);
  });

  it("makes a decision list of one model", async () => {
    mountDeciding();
    await create("judge");
    fireEvent.click(button("Add local-a"));
    screen.getByRole("combobox", { name: "What it answers" }).focus();
    await userEvent.keyboard("{Enter}");
    (await screen.findByRole("option", { name: "Decisions" })).focus();
    await userEvent.keyboard("{Enter}");
    expect(save()).toBeDisabled();
    fireEvent.click(button("Add card"));
    fireEvent.click(save());
    await sent("/decisions/stable/judge", ["card"]);
  });

  it("shows no decisions where there are none", async () => {
    mount();
    await create("writing");
    expect(screen.queryByText("What it answers")).toBeNull();
    expect(decisionModels(blank, rows)).toEqual([]);
  });

  it("saves and clears the time after which a chat list moves on", async () => {
    request.mockResolvedValue({ ...saved, effective: { chat: { stable: { existing: [{ model: "local-a", move_on_after_seconds: 8 }, "gone"] } } } });
    mount();
    await menu("Edit");
    editor().querySelectorAll("summary").forEach((summary) => fireEvent.click(summary));
    const [field, ...others] = within(editor()).getAllByLabelText("Move on after");
    expect(others).toEqual([]); // nothing follows the last model
    fireEvent.change(field, { target: { value: "" } });
    fireEvent.click(save());
    await sent("/chat/stable/existing", ["local-a", "gone"]);
    expect(["", "0.1", "600", "0.05", "601", "x"].map(validWait)).toEqual([true, true, true, false, false, false]);
  });

  it("does not promise to remove a shipped list, escapes pointers and surfaces the first problem", () => {
    expect(listsFrom({ ...saved, entries: [{ ...saved.entries[0], release_value: ["local-a", "gone"] }] })[0]?.removable).toBe(false);
    expect(pointer("a/~b")).toBe("/chat/stable/a~1~0b");
    expect(nameIssue("local-a", rows, [], false)).toBe("That name is already in use.");
    expect(nameIssue("MY NAME", rows, [], false)).toBeTruthy();
    expect([validPercent(""), validPercent("1"), validPercent("82.5"), validPercent("100"), validPercent("101"), validPercent("0.5")]).toEqual([true, true, true, true, false, false]);
    expect(choices(rows, listsFrom(saved), [], "Studio plan").map((item) => item.id)).toEqual(["plan-b"]);
    expect(errorCopy(new ApiError("config_invalid", "Rejected", 422, { problems: [{ message: "Use another name." }] }), "")).toBe("Use another name.");
  });
});
