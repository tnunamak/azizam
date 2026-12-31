import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, type Service } from "@/lib/api";
import * as api from "@/lib/api";
import { modesApi, modesKey, type EngineModes, type RunningMode } from "@/lib/engine-modes";
import { Modes } from "./modes";

const viewer = vi.hoisted(() => ({ admin: true, role: "owner" }));
vi.mock("@/components/shell/session", () => ({ useViewer: () => viewer }));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));
vi.mock("@/lib/toast", () => ({ toast }));
for (const method of ["hasPointerCapture", "setPointerCapture", "releasePointerCapture", "scrollIntoView"])
  Object.defineProperty(HTMLElement.prototype, method, { configurable: true, value: () => false });

const engine = (id: string, name: string, capabilities: string[], enabled = true) =>
  ({ id, name, capabilities, enabled, config: {} }) as unknown as Service;
const engines = [
  engine("a", "Local chat", ["chat"]),
  engine("b", "Voices", ["speech"]),
  engine("c", "Old pictures", ["image"], false),
];
const names = new Map(engines.map((item) => [item.id, item.name]));
const training = { id: "training", name: "Reserved for training", engines: ["a", "b"], reason: "Training a voice" };
const today = new Date(2026, 11, 29, 12);
const started_at = Math.floor(today.getTime() / 1000) - 600;
const running = (over: Partial<RunningMode> = {}): RunningMode => ({
  id: "training",
  run_id: "run-1",
  name: "Reserved for training",
  sentence: "The owner has kept this out of use since 9:40 PM: Training a voice.",
  started_at,
  ends_at: null,
  engines: [
    { id: "a", state: "finishing", work: 2 },
    { id: "b", state: "off", at: started_at },
  ],
  ...over,
});
const answer = (over: Partial<EngineModes> = {}): EngineModes => ({ modes: [training], running: null, revision: "r1", ...over });

function mount(first: EngineModes | Error, client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })) {
  const list = vi.spyOn(modesApi, "list");
  if (first instanceof Error) list.mockRejectedValue(first);
  else list.mockResolvedValue(first);
  render(
    <QueryClientProvider client={client}>
      <Modes engines={engines} engineName={(id) => names.get(id) ?? id} />
    </QueryClientProvider>,
  );
  return list;
}

beforeEach(() => {
  viewer.role = "owner";
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(today);
  // Radix Checkbox measures itself; jsdom has no ResizeObserver.
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("turns a mode on with one press and then shows what each engine is doing", async () => {
  const user = userEvent.setup();
  mount(answer());
  const start = vi.spyOn(modesApi, "start").mockResolvedValue(answer({ running: running() }));
  await user.click(await screen.findByRole("button", { name: "Turn on Reserved for training" }));
  expect(start).toHaveBeenCalledExactlyOnceWith("training", "r1");
  const panel = await screen.findByRole("region", { name: "Reserved for training is on" });
  const rows = within(within(panel).getByRole("list", { name: "Engines kept off" })).getAllByRole("listitem");
  expect(rows[0]).toHaveTextContent("Local chatFinishing 2 requests");
  expect(rows[1]).toHaveTextContent("VoicesOff since 11:50 AM");
  expect(panel).toHaveTextContent("Training a voice.");
  expect(screen.queryByRole("button", { name: "Turn on Reserved for training" })).toBeNull();
});

it("goes back to normal with one press", async () => {
  const user = userEvent.setup();
  mount(answer({ running: running() }));
  const normal = vi.spyOn(modesApi, "normal").mockResolvedValue(answer());
  await user.click(await screen.findByRole("button", { name: "Back to normal" }));
  expect(normal).toHaveBeenCalledOnce();
  await waitFor(() => expect(screen.queryByText("Reserved for training is on")).toBeNull());
  expect(screen.getByRole("button", { name: "Turn on Reserved for training" })).toBeEnabled();
});

const conflict = new ApiError("settings_conflict", "Settings changed elsewhere", 412);

it("only ends the run the owner saw and reloads if it changed", async () => {
  const user = userEvent.setup();
  const list = mount(answer({ running: running() }));
  const send = vi.spyOn(api, "adminFetch").mockRejectedValue(conflict);
  const back = await screen.findByRole("button", { name: "Back to normal" });
  list.mockResolvedValue(answer({ revision: "r2", running: running({ name: "Quiet night" }) }));
  await user.click(back);
  expect(send).toHaveBeenCalledExactlyOnceWith("/admin/api/engine-modes/normal",
    expect.objectContaining({ method: "POST", headers: { "If-Match": '"r1"' } }));
  expect(await screen.findByText("Quiet night is on")).toBeVisible();
  expect(toast.error).toHaveBeenCalledWith("The modes changed meanwhile", expect.anything());
});

it("deletes only the version in the confirmation even if the list refreshes underneath", async () => {
  const user = userEvent.setup();
  const client = new QueryClient();
  const list = mount(answer(), client);
  const send = vi.spyOn(api, "adminFetch").mockRejectedValue(conflict);
  await user.click(await screen.findByRole("button", { name: "Actions for Reserved for training" }));
  await user.click(await screen.findByRole("menuitem", { name: "Delete mode" }));
  const dialog = await screen.findByRole("dialog");
  client.setQueryData(modesKey, answer({ revision: "r2", modes: [{ ...training, name: "Quiet night" }] }));
  expect(await screen.findByText("Quiet night")).toBeInTheDocument();
  list.mockResolvedValue(answer({ revision: "r3", modes: [] }));
  await user.click(within(dialog).getByRole("button", { name: "Delete mode" }));
  expect(send).toHaveBeenCalledExactlyOnceWith("/admin/api/engine-modes/training",
    { method: "DELETE", headers: { "If-Match": '"r1"' } });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(await screen.findByText(/Keep some engines out of use/)).toBeVisible();
  expect(toast.error).toHaveBeenCalledWith("The modes changed meanwhile", expect.anything());
});

it("keeps the mode on the page and says so when going back fails", async () => {
  const user = userEvent.setup();
  mount(answer({ running: running() }));
  vi.spyOn(modesApi, "normal").mockRejectedValue(new ApiError("unexpected_response", "POST /x failed (502)", 502));
  await user.click(await screen.findByRole("button", { name: "Back to normal" }));
  await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Could not go back to normal", { description: "The mode is still on. Try again." }));
  expect(screen.getByText("Reserved for training is on")).toBeVisible();
});

it.each([
  [{ id: "a", state: "not_managed" }, "Gets no new work", "Azizam cannot stop this engine, so it may still use memory. Stop it yourself if you need the space."],
  [{ id: "a", state: "not_managed", memory: "given_back" as const }, "Gets no new work", "Azizam cannot stop this engine. It gave its memory back."],
  [{ id: "a", state: "not_managed", memory: "kept" as const }, "Gets no new work", "Azizam cannot stop this engine, so it may still use memory. Stop it yourself if you need the space."],
  [{ id: "a", state: "releasing_memory" }, "Giving memory back", ""],
  [{ id: "a", state: "still_running", why: "It did not answer." }, "Did not stop", "It did not answer."],
  [{ id: "a", state: "running_again" }, "Running again", "Something outside Azizam started it."],
  [{ id: "a", state: "already_off" }, "Was already off", ""],
  [{ id: "gone", state: "missing" }, "No longer set up", ""],
])("says plainly what the owner must know: %o", async (row, word, note) => {
  mount(answer({ running: running({ engines: [row] }) }));
  const item = within(await screen.findByRole("list", { name: "Engines kept off" })).getByRole("listitem");
  expect(item).toHaveTextContent(word);
  if (note) expect(item).toHaveTextContent(note);
});

it("reminds the owner after the planned end, and does not end the mode", async () => {
  mount(answer({ running: running({ ends_at: started_at + 60 }) }));
  expect(await screen.findByText(/You planned to end this at .* It stays on until you go back to normal\./)).toBeVisible();
  expect(screen.getByRole("button", { name: "Back to normal" })).toBeEnabled();
});

it("goes back to normal by itself at the end time, unless the owner only wants a reminder", async () => {
  const user = userEvent.setup();
  mount(answer({ running: running() }));
  const at = Math.floor(new Date(2026, 11, 29, 20).getTime() / 1000);
  const start = vi.spyOn(modesApi, "start")
    .mockResolvedValueOnce(answer({ running: running({ ends_at: at, switch_back: true }) }))
    .mockResolvedValueOnce(answer({ running: running({ ends_at: at, switch_back: false }) }));
  await user.click(await screen.findByRole("button", { name: "Set an end time" }));
  let dialog = within(await screen.findByRole("dialog"));
  expect(dialog.getByRole("radio", { name: "Go back to normal" })).toBeChecked();
  fireEvent.change(dialog.getByLabelText("End"), { target: { value: "2026-12-29T20:00" } });
  await user.click(dialog.getByRole("button", { name: "Save end time" }));
  expect(start).toHaveBeenLastCalledWith("training", "r1", at, true);
  expect(await screen.findByText(/Goes back to normal by itself at 8:00 PM\./)).toBeVisible();

  await user.click(screen.getByRole("button", { name: "Change end time" }));
  dialog = within(await screen.findByRole("dialog"));
  await user.click(dialog.getByRole("radio", { name: "Only remind me" }));
  await user.click(dialog.getByRole("button", { name: "Save end time" }));
  expect(start).toHaveBeenLastCalledWith("training", "r1", at, false);
  expect(await screen.findByText(/planned until 8:00 PM/)).toBeVisible();
});

it("does not start a mode again that ended while its end time was open", async () => {
  const user = userEvent.setup();
  const list = mount(answer({ running: running({ ends_at: started_at + 3600, switch_back: true }) }));
  vi.spyOn(modesApi, "start").mockRejectedValue(new ApiError("settings_conflict", "Settings changed elsewhere", 412));
  await user.click(await screen.findByRole("button", { name: "Change end time" }));
  list.mockResolvedValue(answer({ revision: "r2" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Remove end time" }));
  expect(await screen.findByRole("button", { name: "Turn on Reserved for training" })).toBeVisible();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(toast.error).toHaveBeenCalledWith("The modes changed meanwhile", { description: "Nothing was saved. Look at them again." });
});

it.each([true, false])("keeps the typed time after an unrelated change and waits for another press (on=%s)", async (on) => {
  const user = userEvent.setup();
  const current = on ? running() : null;
  const list = mount(answer({ running: current }));
  const start = vi.spyOn(modesApi, "start").mockRejectedValueOnce(conflict).mockResolvedValueOnce(answer());
  if (on) await user.click(await screen.findByRole("button", { name: "Set an end time" }));
  else {
    await user.click(await screen.findByRole("button", { name: "Actions for Reserved for training" }));
    await user.click(await screen.findByRole("menuitem", { name: "Turn on with an end time" }));
  }
  const dialog = within(await screen.findByRole("dialog"));
  const save = dialog.getByRole("button", { name: on ? "Save end time" : "Turn on" });
  fireEvent.change(dialog.getByLabelText("End"), { target: { value: "2026-12-29T20:00" } });
  await user.click(dialog.getByRole("radio", { name: "Only remind me" }));
  list.mockResolvedValue(answer({ revision: "r2", running: current }));
  await user.click(save);
  expect(await dialog.findByRole("alert")).toHaveTextContent("Nothing was saved");
  expect(dialog.getByLabelText("End")).toHaveValue("2026-12-29T20:00");
  expect(start).toHaveBeenCalledOnce();
  await user.click(save);
  expect(start).toHaveBeenLastCalledWith("training", "r2", new Date(2026, 11, 29, 20).getTime() / 1000, false);
});

it("keeps the typed end time if the modes cannot be read after a conflict", async () => {
  const user = userEvent.setup();
  const list = mount(answer({ running: running() }));
  const start = vi.spyOn(modesApi, "start").mockRejectedValue(conflict);
  await user.click(await screen.findByRole("button", { name: "Set an end time" }));
  const dialog = within(await screen.findByRole("dialog"));
  fireEvent.change(dialog.getByLabelText("End"), { target: { value: "2026-12-29T20:00" } });
  await user.click(dialog.getByRole("radio", { name: "Only remind me" }));
  list.mockRejectedValue(new Error("offline"));
  await user.click(dialog.getByRole("button", { name: "Save end time" }));
  expect(await dialog.findByRole("alert")).toHaveTextContent("Nothing was saved");
  expect(dialog.getByLabelText("End")).toHaveValue("2026-12-29T20:00");
  expect(dialog.getByRole("radio", { name: "Only remind me" })).toBeChecked();
  expect(start).toHaveBeenCalledOnce();
});

it.each([{ run_id: "run-2" }, { ends_at: started_at + 7200 }, { switch_back: false }])(
  "closes the old end time when the run or its schedule changed (%o)", async (change) => {
    const user = userEvent.setup();
    const current = running({ ends_at: started_at + 3600, switch_back: true });
    const list = mount(answer({ running: current }));
    const start = vi.spyOn(modesApi, "start").mockRejectedValue(conflict);
    await user.click(await screen.findByRole("button", { name: "Change end time" }));
    list.mockResolvedValue(answer({ revision: "r2", running: { ...current, ...change } }));
    await user.click(screen.getByRole("button", { name: "Save end time" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(start).toHaveBeenCalledOnce();
  },
);

it("includes the date and year for a switch back in the new year", async () => {
  const ends_at = new Date(2027, 0, 1, 1).getTime() / 1000;
  mount(answer({ running: running({ ends_at, switch_back: true }) }));
  expect(await screen.findByText(/Goes back to normal by itself at Jan 1, 2027, 1:00 AM/)).toBeVisible();
});

it("explains how to end the mode by hand if it stays on for a minute", async () => {
  vi.useRealTimers();
  vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
  vi.setSystemTime(today);
  mount(answer({ running: running({ ends_at: today.getTime() / 1000, switch_back: true }) }));
  expect(await screen.findByText("The end time has come. Going back to normal.")).toBeVisible();
  act(() => { vi.advanceTimersByTime(60_000); });
  expect(screen.getByText(/still on.*Back to normal/)).toBeVisible();
});

it("makes a mode from a list of engines, without typing an engine's name", async () => {
  const user = userEvent.setup();
  mount(answer({ modes: [] }));
  const create = vi.spyOn(modesApi, "create").mockResolvedValue(answer());
  await user.click(await screen.findByRole("button", { name: "Make a mode" }));
  const dialog = await screen.findByRole("dialog");
  const save = within(dialog).getByRole("button", { name: "Save mode" });
  await user.type(within(dialog).getByLabelText("Name"), " Quiet night ");
  expect(save).toBeDisabled();
  expect(within(dialog).getByText("Images · Already off", { exact: false })).toBeVisible();
  await user.click(within(dialog).getByRole("checkbox", { name: /Voices/ }));
  await user.click(save);
  expect(create).toHaveBeenCalledExactlyOnceWith({ name: "Quiet night", reason: "", engines: ["b"] });
  expect(await screen.findByRole("button", { name: "Turn on Reserved for training" })).toBeVisible();
});

it("saves the version the owner opened and waits for confirmation after a conflict", async () => {
  const user = userEvent.setup();
  const client = new QueryClient();
  const list = mount(answer(), client);
  const update = vi.spyOn(modesApi, "update")
    .mockRejectedValueOnce(new ApiError("settings_conflict", "Settings changed elsewhere", 412))
    .mockResolvedValueOnce(answer({ revision: "r3" }));
  await user.click(await screen.findByRole("button", { name: "Actions for Reserved for training" }));
  await user.click(await screen.findByRole("menuitem", { name: "Edit mode" }));
  const dialog = await screen.findByRole("dialog");
  await user.type(within(dialog).getByLabelText("Reason"), " tonight");
  client.setQueryData(modesKey, answer({ revision: "r2", modes: [{ ...training, name: "Quiet night" }] }));
  expect(await screen.findByText("Quiet night")).toBeInTheDocument();
  list.mockResolvedValue(answer({ revision: "r2" }));
  await user.click(within(dialog).getByRole("button", { name: "Save mode" }));
  expect(await within(dialog).findByRole("alert")).toHaveTextContent("Your changes are still here");
  expect(update).toHaveBeenCalledExactlyOnceWith("training", expect.objectContaining({ reason: "Training a voice tonight" }), "r1");
  expect(within(dialog).getByLabelText("Reason")).toHaveValue("Training a voice tonight");
  await waitFor(() => expect(list).toHaveBeenCalledTimes(2));
  await user.click(within(dialog).getByRole("button", { name: "Save mode" }));
  await waitFor(() => expect(update).toHaveBeenLastCalledWith("training", expect.objectContaining({ reason: "Training a voice tonight" }), "r2"));
});

it("shows an admin the running mode, without buttons that only the owner may use", async () => {
  viewer.role = "admin";
  mount(answer({ running: running() }));
  expect(await screen.findByText("Reserved for training is on")).toBeVisible();
  for (const name of ["Back to normal", "Make a mode", "Set an end time", "Actions for Reserved for training"])
    expect(screen.queryByRole("button", { name })).toBeNull();
});
