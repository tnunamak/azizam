import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { storeHomeHandoff, takeHomeHandoff } from "@/app/_home/handoff";
import TryPage from "./page";

// Try shows what the catalog lists. Every kind, workflow, field and model below is invented, except in the last tests, which
// compare the Photo to 3D form with the one main cc607f3d5 showed for two workflows shaped like the ones in use.
vi.mock("@google/model-viewer", () => ({}));
const mocks = vi.hoisted(() => ({ params: new URLSearchParams() }));
vi.mock("next/navigation", () => ({ useSearchParams: () => mocks.params }));
// Plain functions: the test setup restores every mock before a test, and that would drop a mocked answer.
vi.mock("@/lib/account-api", () => ({
  accountApi: {
    session: async () => ({ authenticated: true, apps: [{ id: "app", name: "Try" }] }),
    tryKey: async () => ({ id: "key", api_key: "test-secret", reused: false, app_name: "Try" }),
    revokeKey: async () => undefined,
    promptMemory: async () => ({ prompt_memory: null }),
    requestHistory: async () => ({
      keep: true, retention: "7_days", parts: ["accepted"], choices: ["7_days"], allowed_parts: ["accepted"], notice_due: false,
    }),
  },
}));

const fetchMock = vi.fn();
const chatModel = { id: "chat-a", name: "Chat model", capabilities: ["chat"], locality: "local" };
const posts = () => fetchMock.mock.calls.filter(([, init]) => init?.method === "POST") as [string, RequestInit][];

function serve(workflows: unknown[], models: Record<string, unknown> = { aliases: [], models: [chatModel] }) {
  fetchMock.mockReset().mockImplementation(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      return url.includes("/3d/") || url.endsWith("/audio/speech")
        ? new Response(new Blob(["bytes"]), { headers: { "content-type": url.includes("/3d/") ? "model/gltf-binary" : "audio/mpeg" } })
        : Response.json({ data: [] });
    }
    return Response.json(url.includes("/me/api/workflows") ? { workflows } : models);
  });
}

beforeEach(() => {
  Object.defineProperty(HTMLElement.prototype, "hasPointerCapture", { configurable: true, value: () => false });
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value: () => {} });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:made"), revokeObjectURL: vi.fn() }));
  mocks.params = new URLSearchParams();
  sessionStorage.clear();
  takeHomeHandoff(null);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const clip = {
  id: "clip.generate.reel", title: "Reel maker", capability: "video", outputs: [{ media_type: "video/mp4" }],
  inputs: [{ name: "prompt", type: "string", required: true }],
  example_request: { path: "/v1/reels", content_type: "application/json", body: {} },
};
const scent = {
  id: "scent.blend.mist-nine", short_id: "mist-nine", title: "Mist Nine", capability: "scent_blend",
  outputs: [{ media_type: "application/json" }],
  inputs: [
    { name: "prompt", type: "string", required: true, label: "a mood" },
    { name: "drops", type: "integer", required: true, minimum: 1, maximum: 6, default: 3, label: "drops of oil" },
    { name: "base", type: "string", enum: ["cedar", "musk"], default: "musk", choice_labels: { musk: "Soft musk" } },
  ],
  example_request: { path: "/gateway/v1/workflows/scent.blend.mist-nine/run", content_type: "application/json", body: {} },
};

test("a kind of work Try has never heard of opens its own workflow and runs the words from Home", async () => {
  serve([clip, scent]);
  vi.spyOn(HTMLFormElement.prototype, "requestSubmit").mockImplementation(function (this: HTMLFormElement) {
    this.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  mocks.params = new URLSearchParams("capability=scent_blend&model=mist-nine");
  storeHomeHandoff({ capability: "scent_blend", model: "mist-nine", prompt: "a pine forest after rain" });
  render(<TryPage />);

  expect(await screen.findByText("Showing scent blend workflows.")).toBeVisible();
  expect(screen.getByRole("tab", { name: "Videos and more" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Mist Nine");
  await waitFor(() => expect(posts()).toHaveLength(1));
  const [url, init] = posts()[0];
  expect(url).toBe("/gateway/v1/workflows/scent.blend.mist-nine/run");
  expect(JSON.parse(String(init.body))).toEqual({ prompt: "a pine forest after rain", drops: 3, base: "musk", model: "mist-nine" });
  // The link's model is the workflow's name, not a chat model.
  await userEvent.click(screen.getByRole("tab", { name: "Chat" }));
  expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Chat model");
});

test("the form of that workflow keeps its own bounds", async () => {
  serve([clip, scent]);
  mocks.params = new URLSearchParams("capability=scent_blend");
  render(<TryPage />);
  const drops = await screen.findByRole("spinbutton", { name: /Drops of oil/ });
  expect(drops).toHaveValue(3);
  expect(drops).toHaveAttribute("max", "6");
  await userEvent.type(screen.getByRole("textbox", { name: /Mood/ }), "calm");
  await userEvent.clear(drops);
  await userEvent.type(drops, "9");
  await userEvent.click(screen.getByRole("button", { name: "Run" }));
  expect(await screen.findByText("Drops of oil must be at most 6.")).toBeVisible();
  expect(posts()).toHaveLength(0);
});

test("a word no workflow makes still opens Chat, with the link's model", async () => {
  serve([clip]);
  mocks.params = new URLSearchParams("capability=scent_blend&model=mist-nine");
  render(<TryPage />);
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("from your link, not in your list"));
  expect(screen.getByRole("tab", { name: "Chat" })).toHaveAttribute("aria-selected", "true");
});

test("an invented model of a new intent takes the tab, the voices and the default its catalog row gives", async () => {
  serve([], {
    aliases: [],
    capability_presentations: { tabs: { "hum.render": "speech" }, category_choices: [], text_image_intents: [], text_image_task: "none" },
    models: [{
      id: "zephyr-nine", title: "Zephyr Nine", capabilities: ["hum.render"],
      speech_voices: { voices: [{ id: "low", name: "Low hum" }, { id: "high", name: "High hum" }], default_voice: "high", allow_other: false },
    }],
  });
  mocks.params = new URLSearchParams("capability=speech");
  render(<TryPage />);
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("Zephyr Nine"));
  await userEvent.type(screen.getByRole("textbox", { name: "Prompt" }), "hello");
  await userEvent.click(screen.getByRole("button", { name: "Run" }));
  await waitFor(() => expect(posts()).toHaveLength(1));
  expect(JSON.parse(String(posts()[0][1].body))).toMatchObject({ model: "zephyr-nine", voice: "high", input: "hello" });
});

const picture = { name: "image", type: "string", required: true, accepted: true, asset: true, media_type: "image/*", label: "picture", help: "The picture to turn into a 3D model." };
const detail = {
  name: "resolution", type: "integer", enum: [512, 1024, 1536], default: 1024, accepted: true, label: "detail",
  help: "Geometry resolution. Higher is slower.", choice_labels: { 512: "Low detail (fastest)", 1024: "Medium detail", 1536: "High detail (slowest)" },
};
const variation = { name: "seed", type: "integer", minimum: 0, maximum: 4294967295, accepted: true, label: "variation number", help: "Reuse this number and the same picture for a similar model." };
const cutout = {
  name: "bg_removal", type: "string", enum: ["threshold", "birefnet"], accepted: true, label: "background removal",
  help: "Choose how the background is cut away.", choice_labels: { threshold: "White-background cutout", birefnet: "AI cutout" },
};
const reserved = { name: "extensions", type: "object", accepted: true, label: "extensions", help: "Reserved." };
const mesh = (id: string, rank: number, inputs: unknown[]) => ({
  id: `mesh.generate.${id}`, short_id: id, title: id, capability: "mesh", selection_rank: rank, inputs,
  availability: { available: true, status: "ready" }, outputs: [{ media_type: "model/gltf-binary" }],
});
// The gateway stores an owner's workflow with its inputs in alphabetical order.
const [firstChoice, secondChoice] = [mesh("demo-one", 1, [picture, detail, variation]), mesh("demo-two", 2, [cutout, reserved, picture, detail, variation])];

async function photoForm(container: HTMLElement): Promise<HTMLFormElement> {
  await userEvent.click(await screen.findByRole("tab", { name: "Photo to 3D" }));
  return container.querySelector<HTMLFormElement>("form:has(#mesh-picture)")!;
}
const make = async (form: HTMLFormElement) => {
  await userEvent.upload(form.querySelector<HTMLInputElement>('input[type="file"]')!, new File(["png"], "mug.png", { type: "image/png" }));
  await userEvent.click(within(form).getByRole("button", { name: "Make 3D model" }));
  await waitFor(() => expect(posts()).toHaveLength(1));
  return [...(posts()[0][1].body as FormData).entries()].map(([name, value]) => [name, value instanceof File ? value.name : value]);
};

test("a 3D workflow with settings of its own shows those and no others", async () => {
  serve([mesh("clay-oven", 1, [
    { name: "photo", type: "string", required: true, accepted: true, asset: true, media_type: "image/*", label: "a photo" },
    { name: "glaze", type: "string", enum: ["matte", "gloss"], default: "gloss", choice_labels: { gloss: "Shiny" }, accepted: true, help: "How the surface looks." },
    { name: "kiln_minutes", type: "integer", minimum: 5, maximum: 60, accepted: true },
  ])]);
  const { container } = render(<TryPage />);
  const form = await photoForm(container);
  expect([...form.querySelectorAll("label > span:first-child")].map((label) => label.textContent)).toEqual(["Glaze", "Kiln minutes"]);
  expect(within(form).getByText("How the surface looks.")).toBeVisible();
  expect(within(form).getByRole("option", { name: "Shiny", selected: true })).toBeTruthy();
  expect(await make(form)).toEqual([["photo", "mug.png"], ["glaze", "gloss"], ["model", "mesh.generate.clay-oven"]]);
});

test("a link that names the second 3D workflow runs that one; without a name it is the first choice", async () => {
  serve([firstChoice, secondChoice]);
  mocks.params = new URLSearchParams("workflow=mesh.generate.demo-two");
  const linked = render(<TryPage />);
  expect(await make(await photoForm(linked.container))).toEqual([["image", "mug.png"], ["resolution", "1024"], ["model", "mesh.generate.demo-two"]]);
  linked.unmount();
  sessionStorage.clear();

  serve([firstChoice, secondChoice]);
  mocks.params = new URLSearchParams();
  const plain = render(<TryPage />);
  expect(await make(await photoForm(plain.container))).toEqual([["image", "mug.png"], ["resolution", "1024"], ["model", "mesh.generate.demo-one"]]);
});

test("a 3D workflow that leaves the list keeps the picture and the settings in the form", async () => {
  serve([firstChoice, secondChoice]);
  mocks.params = new URLSearchParams("workflow=mesh.generate.demo-two");
  const { container } = render(<TryPage />);
  const form = await photoForm(container);
  await userEvent.selectOptions(within(form).getByLabelText(/^Detail/), "1536");
  // The first run prepares a key, and that reads the list again: the workflow of the link is gone.
  serve([firstChoice]);
  await make(form);
  await waitFor(() => expect(screen.queryByText("Background removal")).toBeNull());
  const again = await within(form).findByRole("button", { name: "Make 3D model" });
  await waitFor(() => expect(again).toBeEnabled());
  await userEvent.click(again);
  await waitFor(() => expect(posts()).toHaveLength(2));
  const sent = posts()[1][1].body as FormData;
  expect([(sent.get("image") as File).name, sent.get("resolution"), sent.get("model")]).toEqual(["mug.png", "1536", "mesh.generate.demo-one"]);
});

const markup = (element: Element) => element.innerHTML.replace(/«\w+»|:r\w+:|_r_\w+_/g, "ID").replaceAll("><", ">\n<");

test("the form of a workflow with all of today's settings is the form it was", async () => {
  serve([firstChoice, secondChoice]);
  mocks.params = new URLSearchParams("workflow=mesh.generate.demo-two");
  const { container } = render(<TryPage />);
  await expect(markup(await photoForm(container))).toMatchFileSnapshot("__fixtures__/photo-to-3d-form.html");
});

test("the first choice shows the same form without the setting it does not take", async () => {
  serve([firstChoice, secondChoice]);
  const { container } = render(<TryPage />);
  const form = await photoForm(container);
  const other = document.createElement("div");
  other.innerHTML = form.innerHTML;
  expect(within(form).queryByText("Background removal")).toBeNull();
  cleanup();

  mocks.params = new URLSearchParams("workflow=mesh.generate.demo-two");
  const full = await photoForm(render(<TryPage />).container);
  within(full).getByText("Background removal").closest("label")!.remove();
  expect(markup(other)).toBe(markup(full));
});
