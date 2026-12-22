import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, beforeEach, expect, it, vi } from "vitest";
import AppsPage from "./page";
import {
  api,
  queryKeys,
  type AccessPlan,
  type Credential,
  type MintedCredential,
} from "@/lib/api";
import { productApi } from "@/lib/product-api";
import { peopleApi } from "@/app/people/people-api";
import type { ModelsCatalog } from "@/lib/product-api-types";
import { ViewerContext, type Viewer } from "@/components/shell/session";
import {
  accountApi,
  type AccountApp,
  type AccountSnapshot,
  type CredentialAccess,
} from "@/lib/account-api";

const navigation = vi.hoisted(() => ({ search: "" }));

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(navigation.search),
}));
vi.mock("@/lib/toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/toast")>()),
  toast: { success: vi.fn(), error: vi.fn() },
}));
vi.mock("@/lib/account-api", () => ({
  accountApi: {
    session: vi.fn(),
    discovery: vi.fn(),
    createApp: vi.fn(),
    mintKey: vi.fn(),
    credentialAccess: vi.fn(),
    revokeKey: vi.fn(),
    replaceKey: vi.fn(),
    mcpConnections: vi.fn(),
    revokeMcpConnection: vi.fn(),
  },
}));

const app: AccountApp = {
  id: "saved-app",
  name: "My laptop",
  kind: "app",
  disabled_at: null,
  created_at: 1800000000,
  access_plan: null,
  can_mint_keys: true,
  credentials: [],
};
const snapshot: AccountSnapshot = {
  authenticated: true,
  csrf_token: "test",
  apps: [],
};

const member: Viewer = {
  authenticated: true,
  name: "Sam",
  email: null,
  role: "member",
  admin: false,
};
const owner: Viewer = { ...member, name: "Avery", role: "owner", admin: true };
const familyPlan = { id: "plan_family", name: "Family", summary: "Chat and Images." };
const plans = [
  { id: "plan_family", name: "Family", summary: "Chat and Images." },
  { id: "plan_local", name: "Local only", summary: "Chat. No paid models." },
] as AccessPlan[];
const catalog = {
  aliases: [
    { id: "house-chat", capability: "chat", capabilities: [{ capability: "chat" }], recommended: true },
    { id: "house-whisper", capability: "transcribe", capabilities: [{ capability: "transcribe" }] },
  ],
  models: [],
} as unknown as ModelsCatalog;
const defaultCredentialAccess: CredentialAccess = {
  credential: {
    id: "new-key",
    prefix: "test",
    display_name: "My laptop",
    app_id: "saved-app",
  },
  capabilities: [
    { intent: "chat.generate", capability: "chat", model: "house-chat" },
    { intent: "audio.transcriptions", capability: "transcribe", model: "house-whisper" },
  ],
};
const accessForCredential = (
  id: string,
  capabilities: CredentialAccess["capabilities"],
  appId = "saved-app",
): CredentialAccess => ({
  credential: {
    ...defaultCredentialAccess.credential,
    id,
    app_id: appId,
  },
  capabilities,
});

beforeAll(() => {
  // Radix radio groups measure their items with ResizeObserver, which jsdom lacks.
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  Element.prototype.hasPointerCapture ??= () => false;
  Element.prototype.setPointerCapture ??= () => undefined;
  Element.prototype.releasePointerCapture ??= () => undefined;
  Element.prototype.scrollIntoView ??= () => undefined;
});

beforeEach(() => {
  vi.spyOn(api.accessPlans, "list").mockReset().mockResolvedValue(plans);
  vi.spyOn(api.apps, "setAccessPlan").mockReset().mockResolvedValue({} as never);
  vi.spyOn(productApi, "models").mockReset().mockResolvedValue(catalog);
  navigation.search = "";
  vi.mocked(accountApi.session).mockReset().mockResolvedValue(snapshot);
  vi.mocked(accountApi.discovery).mockResolvedValue({ recipes: {} });
  vi.mocked(accountApi.credentialAccess)
    .mockReset()
    .mockResolvedValue(defaultCredentialAccess);
  vi.mocked(accountApi.mcpConnections).mockReset().mockResolvedValue([]);
  vi.mocked(accountApi.revokeMcpConnection).mockReset().mockResolvedValue({});
  vi.mocked(accountApi.createApp).mockReset().mockResolvedValue(app);
  vi.mocked(accountApi.mintKey)
    .mockReset()
    .mockRejectedValue(new Error("Key creation failed"));
});
afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.restoreAllMocks();
});

function renderApps(viewer: Viewer = member) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ViewerContext.Provider value={viewer}>
        <AppsPage />
      </ViewerContext.Provider>
    </QueryClientProvider>,
  );
  return client;
}

const mintedKey: MintedCredential = {
  id: "new-key",
  subject_kind: "app",
  subject_id: app.id,
  app_id: app.id,
  prefix: "test",
  display_name: "My laptop",
  scopes: [],
  created_at: 1800000000,
  expires_at: null,
  revoked_at: null,
  last_used_at: null,
  api_key: "test-key-only",
};

function openMenu(appName: string) {
  const trigger = screen.getByRole("button", {
    name: `Actions for ${appName}`,
  });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: "Enter" });
}

it("marks only the personal app whose key the cut-over removes, and its Replace key button replaces that key", async () => {
  const oldKey = {
    prefix: "opk_test",
    id: "old-key",
    created_by: null,
    last_used_at: null,
    cutover: "replace",
  } as Credential;
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [
      { ...app, kind: "personal", credentials: [oldKey] },
      {
        ...app,
        id: "fresh-app",
        name: "Phone",
        kind: "personal",
        credentials: [{ ...oldKey, id: "fresh-key", created_by: "member", cutover: undefined }],
      },
    ],
  });
  vi.mocked(accountApi.replaceKey).mockResolvedValue({
    credential: { ...mintedKey, id: "new-key" },
    replaced_credential_id: "old-key",
  });
  renderApps();
  const row = within(
    (await screen.findByRole("heading", { name: "My laptop" })).closest("li")!,
  );
  expect(row.getByText(/Needs a new key/)).toBeVisible();
  const fresh = within(
    screen.getByRole("heading", { name: "Phone" }).closest("li")!,
  );
  expect(fresh.queryByText(/Needs a new key/)).toBeNull();
  expect(fresh.queryByRole("button", { name: "Replace key" })).toBeNull();
  expect(screen.queryByText(/Older keys with no recorded creator/)).toBeNull();

  fireEvent.click(row.getByRole("button", { name: "Replace key" }));

  expect(
    await screen.findByRole("heading", { name: "New key for My laptop" }),
  ).toBeVisible();
  expect(accountApi.replaceKey).toHaveBeenCalledWith("old-key");
  expect(accountApi.mintKey).not.toHaveBeenCalled();
  await waitFor(() => expect(accountApi.credentialAccess).toHaveBeenCalledWith("new-key"));
  expect(
    screen.queryByRole("heading", { name: "Rotate keys for My laptop?" }),
  ).toBeNull();
});

it("leaves a personal app's row without a Replace key button when more than one key needs replacing", async () => {
  const oldKey = {
    prefix: "opk_test",
    id: "old-key",
    created_by: null,
    last_used_at: null,
    cutover: "replace",
  } as Credential;
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [
      {
        ...app,
        kind: "personal",
        credentials: [oldKey, { ...oldKey, id: "second-key" }],
      },
    ],
  });
  renderApps();
  const row = within(
    (await screen.findByRole("heading", { name: "My laptop" })).closest("li")!,
  );
  expect(row.getByText(/Needs a new key/)).toBeVisible();
  expect(row.queryByRole("button", { name: "Replace key" })).toBeNull();
  expect(accountApi.replaceKey).not.toHaveBeenCalled();
});

it("gives a personal app's key that can be kept no row button, so keeping it is its one remedy", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [
      {
        ...app,
        kind: "personal",
        credentials: [{ id: "old-key", prefix: "opk_test", created_by: null, cutover: "keep" } as Credential],
      },
    ],
  });
  renderApps();
  const row = within(
    (await screen.findByRole("heading", { name: "My laptop" })).closest("li")!,
  );
  expect(row.queryByText(/Needs a new key/)).toBeNull();
  expect(row.queryByRole("button", { name: "Replace key" })).toBeNull();
});

it("does not mark household app keys, even ones the cut-over removes", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [
      {
        ...app,
        credentials: [{ id: "old-key", prefix: "opk_test", created_by: null, cutover: "replace" } as Credential],
      },
    ],
  });
  renderApps();
  await screen.findByRole("heading", { name: "My laptop" });
  expect(screen.queryByText(/Needs a new key/)).toBeNull();
  expect(screen.queryByRole("button", { name: "Replace key" })).toBeNull();
});

it("lets a member finish a failed rotation later and keeps a notice until old keys are revoked", async () => {
  const withKey = {
    ...app,
    credentials: [{ id: "old-key", prefix: "opk_test", created_by: "member" } as Credential],
  };
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [withKey],
  });
  vi.mocked(accountApi.mintKey).mockResolvedValue(mintedKey);
  vi.mocked(accountApi.revokeKey)
    .mockReset()
    .mockRejectedValueOnce(new Error("The gateway did not answer."));
  renderApps();
  await screen.findByRole("heading", { name: "My laptop" });
  openMenu("My laptop");
  fireEvent.click(await screen.findByRole("menuitem", { name: "Rotate keys" }));
  fireEvent.click(
    screen.getByRole("button", { name: "Create replacement key" }),
  );
  await waitFor(() => expect(accountApi.credentialAccess).toHaveBeenCalledWith("new-key"));
  fireEvent.click(await screen.findByRole("button", { name: /saved/i }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Your new key is saved. Some old keys still work. The gateway did not answer.",
  );
  fireEvent.click(screen.getByRole("button", { name: "Finish later" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  const row = within(
    screen.getByRole("heading", { name: "My laptop" }).closest("li")!,
  );
  expect(row.getByText(/Old keys still work/)).toBeVisible();
  expect(localStorage.getItem("azizam:unfinished-key-rotations")).toBe(
    JSON.stringify({ [app.id]: ["old-key"] }),
  );
  vi.mocked(accountApi.revokeKey).mockResolvedValue({} as never);
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [{ ...withKey, credentials: [] }],
  });
  fireEvent.click(row.getByRole("button", { name: "Revoke old keys" }));
  await waitFor(() =>
    expect(row.queryByText(/Old keys still work/)).toBeNull(),
  );
  expect(accountApi.revokeKey).toHaveBeenLastCalledWith("old-key");
  expect(localStorage.getItem("azizam:unfinished-key-rotations")).toBeNull();
});

it("does not claim an existing keyless app was just created when its key fails", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, apps: [app] });
  renderApps();
  const row = within(
    (await screen.findByRole("heading", { name: "My laptop" })).closest("li")!,
  );
  fireEvent.click(row.getByRole("button", { name: "Add key to My laptop" }));
  fireEvent.click(
    within(screen.getByRole("dialog")).getByRole("button", {
      name: "Create key",
    }),
  );
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Key creation failed");
  expect(alert).not.toHaveTextContent("Your app was created");
});

it("says why keys cannot be created for an app", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [
      {
        ...app,
        can_mint_keys: false,
        access_plan: null,
      },
    ],
  });
  renderApps();
  const row = within(
    (await screen.findByRole("heading", { name: "My laptop" })).closest("li")!,
  );
  expect(row.getByText(/Can't create keys/)).toBeVisible();
  expect(row.queryByRole("button", { name: "Create key" })).toBeNull();
  openMenu("My laptop");
  expect(
    await screen.findByText(
      "This app has no access plan. Ask the owner to choose one.",
    ),
  ).toBeVisible();
  expect(screen.getByRole("menuitem", { name: "Create key" })).toHaveAttribute(
    "aria-disabled",
    "true",
  );
});

it("shows a row-level wait while a key is created from the menu", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [
      {
        ...app,
        credentials: [{ id: "old-key", prefix: "opk_test", created_by: "member" } as Credential],
      },
    ],
  });
  let finish!: (value: MintedCredential) => void;
  vi.mocked(accountApi.mintKey).mockReturnValue(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  renderApps();
  await screen.findByRole("heading", { name: "My laptop" });
  openMenu("My laptop");
  fireEvent.click(
    await screen.findByRole("menuitem", { name: "Create another key" }),
  );
  const row = within(
    screen.getByRole("heading", { name: "My laptop" }).closest("li")!,
  );
  expect(await row.findByRole("status")).toHaveTextContent("Creating key…");
  finish(mintedKey);
  expect(
    await screen.findByRole("heading", { name: "New key for My laptop" }),
  ).toBeVisible();
  expect(row.queryByRole("status")).toBeNull();
});

it("refreshes a partially created app, clears the cancelled draft, and resumes key creation", async () => {
  renderApps();
  await screen.findByText("Connect your first app");
  fireEvent.click(screen.getAllByRole("button", { name: "New app" })[0]);
  fireEvent.change(screen.getByLabelText("App name"), {
    target: { value: "My laptop" },
  });
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, apps: [app] });
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Your app was created",
  );
  expect(
    await screen.findByRole("heading", { name: "My laptop", hidden: true }),
  ).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  fireEvent.click(screen.getByRole("button", { name: "New app" }));
  expect(screen.getByLabelText("App name")).toHaveValue("");
  expect(screen.queryByLabelText("App recipe")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  const card = within(
    screen.getByRole("heading", { name: "My laptop" }).closest("li")!,
  );
  fireEvent.click(card.getByRole("button", { name: "Add key to My laptop" }));
  expect(screen.getByLabelText("App name")).toHaveValue("My laptop");
  vi.mocked(accountApi.mintKey).mockResolvedValueOnce({
    id: "new-key",
    subject_kind: "user",
    subject_id: "member",
    app_id: app.id,
      prefix: "test",
    display_name: "My laptop",
    scopes: [],
    created_at: 1800000000,
    expires_at: null,
    revoked_at: null,
    last_used_at: null,
    api_key: "test-key-only",
  });
  fireEvent.click(
    within(screen.getByRole("dialog")).getByRole("button", {
      name: "Create key",
    }),
  );
  expect(
    await screen.findByRole("heading", { name: "New key for My laptop" }),
  ).toBeVisible();
  expect(accountApi.createApp).toHaveBeenCalledTimes(1);
  expect(accountApi.mintKey).toHaveBeenCalledTimes(2);
  expect(accountApi.mintKey).toHaveBeenLastCalledWith("saved-app", "My laptop");
});

it("keeps a newly created app resumable while the session refresh is still pending", async () => {
  let finishRefresh!: (value: AccountSnapshot) => void;
  const pendingRefresh = new Promise<AccountSnapshot>((resolve) => {
    finishRefresh = resolve;
  });
  const previousApp = { ...app, id: "previous-app", name: "Existing app" };
  vi.mocked(accountApi.session)
    .mockResolvedValueOnce({ ...snapshot, apps: [previousApp] })
    .mockReturnValue(pendingRefresh);
  renderApps();
  await screen.findByRole("heading", { name: "Existing app" });
  fireEvent.click(screen.getByRole("button", { name: "New app" }));
  fireEvent.change(screen.getByLabelText("App name"), {
    target: { value: "My laptop" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Your app was created",
  );
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.getByRole("heading", { name: "Existing app" })).toBeVisible();
  const createdCard = within(
    screen.getByRole("heading", { name: "My laptop" }).closest("li")!,
  );
  fireEvent.click(createdCard.getByRole("button", { name: "Add key to My laptop" }));
  fireEvent.click(
    within(screen.getByRole("dialog")).getByRole("button", {
      name: "Create key",
    }),
  );
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Key creation failed",
  );
  expect(accountApi.createApp).toHaveBeenCalledTimes(1);
  expect(accountApi.mintKey).toHaveBeenCalledTimes(2);
  expect(accountApi.mintKey).toHaveBeenLastCalledWith(app.id, app.name);
  finishRefresh({ ...snapshot, apps: [previousApp, app] });
});

it("says what a new key does with saved words and chats, from the gateway's answer", async () => {
  renderApps();
  await screen.findByText("Connect your first app");
  fireEvent.click(screen.getAllByRole("button", { name: "New app" })[0]);
  fireEvent.change(screen.getByLabelText("App name"), {
    target: { value: "My laptop" },
  });
  vi.mocked(accountApi.mintKey).mockResolvedValueOnce({
    id: "new-key",
    subject_kind: "app",
    subject_id: app.id,
    app_id: app.id,
      prefix: "test",
    display_name: "My laptop",
    scopes: [],
    created_at: 1800000000,
    expires_at: null,
    revoked_at: null,
    last_used_at: null,
    api_key: "test-key-only",
    prompt_memory: { person_id: "member" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  expect(
    await screen.findByText(
      "This key acts as you. Anyone who has it can see your saved words and chats.",
    ),
  ).toBeVisible();
});

it("names an app's access plan on its row instead of showing a bare word", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [{ ...app, access_plan: { id: "plan_old", name: "Old", summary: null, same_as_person: true } }],
  });
  renderApps();
  const row = within(
    (await screen.findByRole("heading", { name: "My laptop" })).closest("li")!,
  );
  expect(row.getByText(/Access plan:/)).toBeVisible();
  // The plan's name opens a note on what it allows. An app on the person's own plan says so in the note.
  fireEvent.click(row.getByRole("button", { name: "Old (yours)" }));
  expect(await screen.findByText(/It is your own plan\./)).toBeVisible();
});

const unfinishedKey = "azizam:unfinished-key-rotations";
const twoKeys = {
  ...app,
  credentials: [
    { id: "old-1", prefix: "opk_test", created_by: "member" } as Credential,
    { id: "old-2", prefix: "opk_test", created_by: "member" } as Credential,
  ],
};

async function startRotation() {
  await screen.findByRole("heading", { name: "My laptop" });
  openMenu("My laptop");
  fireEvent.click(await screen.findByRole("menuitem", { name: "Rotate keys" }));
  fireEvent.click(
    screen.getByRole("button", { name: "Create replacement key" }),
  );
  fireEvent.click(await screen.findByRole("button", { name: /saved/i }));
}

it("keeps Finish later usable when the browser refuses to store the reminder", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [twoKeys],
  });
  vi.mocked(accountApi.mintKey).mockResolvedValue(mintedKey);
  vi.mocked(accountApi.revokeKey)
    .mockReset()
    .mockRejectedValue(new Error("The gateway did not answer."));
  renderApps();
  await startRotation();
  await screen.findByRole("alert");
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new Error("quota");
  });
  fireEvent.click(screen.getByRole("button", { name: "Finish later" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  const row = within(
    screen.getByRole("heading", { name: "My laptop" }).closest("li")!,
  );
  expect(row.getByText(/Old keys still work/)).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent(
    /could not save the reminder/,
  );
  vi.restoreAllMocks();
});

it("still revokes old keys when clearing the stored reminder fails", async () => {
  localStorage.setItem(unfinishedKey, JSON.stringify({ [app.id]: ["old-1"] }));
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [{ ...app, credentials: [{ id: "old-1", prefix: "opk_test" } as Credential] }],
  });
  vi.mocked(accountApi.revokeKey)
    .mockReset()
    .mockResolvedValue({} as never);
  renderApps();
  const row = within(
    (await screen.findByRole("heading", { name: "My laptop" })).closest("li")!,
  );
  vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => {
    throw new Error("blocked");
  });
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [{ ...app, credentials: [] }],
  });
  fireEvent.click(row.getByRole("button", { name: "Revoke old keys" }));
  await waitFor(() =>
    expect(row.queryByText(/Old keys still work/)).toBeNull(),
  );
  expect(accountApi.revokeKey).toHaveBeenCalledWith("old-1");
  vi.restoreAllMocks();
});

it("ignores malformed stored reminders instead of crashing the page", async () => {
  localStorage.setItem(
    unfinishedKey,
    JSON.stringify({ [app.id]: [1, null, "old-1"], other: "old-2", more: 7 }),
  );
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [
      { ...app, credentials: [{ id: "old-1", prefix: "opk_test" } as Credential] },
      {
        ...app,
        id: "other",
        name: "Phone",
        credentials: [{ id: "old-2", prefix: "opk_test" } as Credential],
      },
    ],
  });
  renderApps();
  const laptop = within(
    (await screen.findByRole("heading", { name: "My laptop" })).closest("li")!,
  );
  expect(laptop.getByText(/Old keys still work/)).toBeVisible();
  const phone = within(
    screen.getByRole("heading", { name: "Phone" }).closest("li")!,
  );
  expect(phone.queryByText(/Old keys still work/)).toBeNull();
});

it("stores outstanding old key ids, never the secret, before the first revoke and across a reload", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [twoKeys],
  });
  vi.mocked(accountApi.mintKey).mockResolvedValue(mintedKey);
  let release: () => void = () => {};
  vi.mocked(accountApi.revokeKey)
    .mockReset()
    .mockImplementation(
      () => new Promise((resolve) => (release = () => resolve({} as never))),
    );
  renderApps();
  await startRotation();
  await waitFor(() => expect(accountApi.revokeKey).toHaveBeenCalledTimes(1));
  expect(localStorage.getItem(unfinishedKey)).toBe(
    JSON.stringify({ [app.id]: ["old-1", "old-2"] }),
  );
  expect(JSON.stringify({ ...localStorage })).not.toContain("test-key-only");
  cleanup(); // reload while the first revoke is pending
  renderApps();
  const row = within(
    (await screen.findByRole("heading", { name: "My laptop" })).closest("li")!,
  );
  expect(row.getByText(/Old keys still work/)).toBeVisible();
  release();
});

it("keeps only the still-active old key ids when a later revoke fails, and clears them on completion", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [twoKeys],
  });
  vi.mocked(accountApi.mintKey).mockResolvedValue(mintedKey);
  vi.mocked(accountApi.revokeKey)
    .mockReset()
    .mockResolvedValueOnce({} as never)
    .mockRejectedValueOnce(new Error("The gateway did not answer."))
    .mockResolvedValue({} as never);
  renderApps();
  await startRotation();
  await screen.findByRole("alert");
  expect(localStorage.getItem(unfinishedKey)).toBe(
    JSON.stringify({ [app.id]: ["old-2"] }),
  );
  expect(JSON.stringify({ ...localStorage })).not.toContain("test-key-only");
  fireEvent.click(
    screen.getByRole("button", { name: "Retry revoking old keys" }),
  );
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(localStorage.getItem(unfinishedKey)).toBeNull();
});

it("handles each app deep link once without stealing focus on refresh", async () => {
  navigation.search = `app=${app.id}`;
  const phone = { ...app, id: "phone", name: "Phone" };
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [app, phone],
  });
  const client = renderApps();
  await screen.findByRole("heading", { name: app.name });
  await waitFor(() =>
    expect(document.getElementById(`app-${app.id}`)).toHaveFocus(),
  );
  const newApp = screen.getByRole("button", { name: "New app" });
  newApp.focus();
  act(() => {
    client.setQueryData(["account", "session"], {
      ...snapshot,
      apps: [{ ...app, name: "Updated laptop" }, phone],
    });
  });
  await screen.findByRole("heading", { name: "Updated laptop" });
  expect(newApp).toHaveFocus();
  navigation.search = "app=phone";
  act(() => {
    client.setQueryData(["account", "session"], {
      ...snapshot,
      apps: [{ ...app, name: "Updated again" }, phone],
    });
  });
  await waitFor(() =>
    expect(document.getElementById("app-phone")).toHaveFocus(),
  );
});

it("keeps focus inside a modal during refresh and returns it on cancel", async () => {
  navigation.search = `app=${app.id}`;
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, apps: [app] });
  const client = renderApps();
  await screen.findByRole("heading", { name: app.name });
  const opener = screen.getByRole("button", { name: "New app" });
  opener.focus();
  fireEvent.click(opener);
  const input = screen.getByRole("textbox", { name: "App name" });
  input.focus();
  act(() => {
    client.setQueryData(["account", "session"], {
      ...snapshot,
      apps: [{ ...app, name: "Updated laptop" }],
    });
  });
  await screen.findByRole("heading", { name: "Updated laptop", hidden: true });
  expect(input).toHaveFocus();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(opener).toHaveFocus());
});

it("hands focus to the key reveal, then returns it to the Add key button the key came from", async () => {
  navigation.search = `app=${app.id}`;
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, apps: [app] });
  vi.mocked(accountApi.mintKey).mockResolvedValue(mintedKey);
  renderApps();
  await screen.findByRole("heading", { name: app.name });
  const opener = screen.getByRole("button", { name: "Add key to My laptop" });
  opener.focus();
  fireEvent.click(opener);
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [{ ...app, credentials: [mintedKey] }],
  });
  fireEvent.click(
    within(screen.getByRole("dialog")).getByRole("button", { name: "Create key" }),
  );
  await screen.findByRole("heading", { name: "New key for My laptop" });
  await waitFor(() =>
    expect(screen.getByRole("dialog")).toContainElement(
      document.activeElement as HTMLElement,
    ),
  );
  const saved = screen.getByRole("button", { name: /saved/i });
  saved.focus();
  fireEvent.click(saved);
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Add key to My laptop" })).toHaveFocus(),
  );
});

it("lists the person's sign-in connections apart from their keyed apps, and disconnects one", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [app],
  });
  vi.mocked(accountApi.mcpConnections).mockResolvedValue([
    {
      id: "mcg_chatgpt",
      client_name: "ChatGPT",
      client_id: "https://chatgpt.example/client.json",
      redirect_host: "chatgpt.example",
      created_at: 1800000000,
      last_used_at: null,
    },
  ]);
  renderApps();
  const section = (
    await screen.findByRole("heading", { name: "Signed-in apps" })
  ).closest("section")!;
  const list = await within(section).findByRole("list", { name: "Connections" });
  expect(within(list).getByText("ChatGPT")).toBeVisible();
  // The keyed apps stay in their own list; a connection is not an app row.
  expect(
    within(screen.getByRole("list", { name: "Your apps" })).queryByText("ChatGPT"),
  ).toBeNull();
  fireEvent.click(
    within(list).getByRole("button", { name: "Disconnect ChatGPT" }),
  );
  await waitFor(() =>
    expect(accountApi.revokeMcpConnection).toHaveBeenCalledWith("mcg_chatgpt"),
  );
});

it("says how to make a connection when there is none", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, apps: [app] });
  renderApps();
  expect(await screen.findByText(/No connections yet/)).toBeVisible();
  expect(screen.getByRole("link", { name: "connect one" })).toHaveAttribute(
    "href",
    "/connect",
  );
});

// --- What an app can use (access plan), and the setup guide in the reveal ---

const person = (role: string) => ({
  id: "person",
  email: null,
  name: "Avery",
  role,
  access_plan: familyPlan,
});
const planAccountApp: AccountApp = {
  ...app,
  id: "planned-app",
  name: "Guide app",
  access_plan: { ...familyPlan, same_as_person: true },
  credentials: [{ id: "k1", prefix: "opk_test", created_by: "person" } as Credential],
};

async function openNewApp(name: string) {
  await screen.findByText("Connect your first app");
  fireEvent.click(screen.getAllByRole("button", { name: "New app" })[0]);
  fireEvent.change(screen.getByLabelText("App name"), { target: { value: name } });
  // An administrator must say what the app acts as; most tests here want a personal app.
  const you = screen.queryByRole("radio", { name: /^You/ });
  if (you) fireEvent.click(you);
}
async function choosePlan(label: string, option: string) {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("combobox", { name: label }));
  await user.click(await screen.findByRole("option", { name: option }));
}
const minted = (name: string): MintedCredential => ({ ...mintedKey, display_name: name });

it("lets an owner pick an access plan, and makes the app with it in one request before any key", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("owner") });
  vi.mocked(accountApi.createApp).mockResolvedValue({ ...app, id: "new-app", name: "Dictation" });
  vi.mocked(accountApi.mintKey).mockReset().mockResolvedValue(minted("Dictation"));
  renderApps(owner);
  await openNewApp("Dictation");
  const select = await screen.findByRole("combobox", { name: "Access plan" });
  // A key has no permissions of its own: it gets its app's plan.
  expect(
    screen.getByText(/A key can use only what its app.s access plan allows/),
  ).toBeVisible();
  expect(select).toHaveTextContent("Same as you (Family)");
  expect(screen.getByText("Chat and Images.")).toBeVisible();
  await choosePlan("Access plan", "Local only");
  expect(
    screen.getByText("Chat. No paid models. It never gets more than your own plan allows."),
  ).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  expect(await screen.findByRole("heading", { name: "New key for Dictation" })).toBeVisible();
  expect(accountApi.createApp).toHaveBeenCalledWith("Dictation", { kind: "personal", access_plan: "plan_local" });
  // No follow-up call: the plan is in the create request, so the key can never run under another plan.
  expect(api.apps.setAccessPlan).not.toHaveBeenCalled();
  expect(accountApi.mintKey).toHaveBeenCalledWith("new-app", "Dictation");
});

it("sends 'person' when an owner keeps 'Same as you'", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("owner") });
  vi.mocked(accountApi.mintKey).mockReset().mockResolvedValue(mintedKey);
  renderApps(owner);
  await openNewApp("My laptop");
  fireEvent.click(await screen.findByRole("button", { name: "Create app and key" }));
  await screen.findByRole("heading", { name: "New key for My laptop" });
  expect(accountApi.createApp).toHaveBeenCalledWith("My laptop", { kind: "personal", access_plan: "person" });
  expect(api.apps.setAccessPlan).not.toHaveBeenCalled();
});

it("makes a service app when an administrator picks 'A service', and needs that choice first", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("admin") });
  vi.mocked(accountApi.createApp).mockResolvedValue({ ...app, id: "svc", name: "Nightly job", kind: "service" });
  vi.mocked(accountApi.mintKey).mockReset().mockResolvedValue(minted("Nightly job"));
  renderApps({ ...owner, role: "admin" });
  await screen.findByText("Connect your first app");
  fireEvent.click(screen.getAllByRole("button", { name: "New app" })[0]);
  fireEvent.change(screen.getByLabelText("App name"), { target: { value: "Nightly job" } });
  // Nothing is preselected, so the person must choose.
  expect(screen.getByRole("radio", { name: /^You/ })).not.toBeChecked();
  expect(screen.getByRole("radio", { name: /^A service/ })).not.toBeChecked();
  expect(screen.getByRole("button", { name: "Create app and key" })).toBeDisabled();
  fireEvent.click(screen.getByRole("radio", { name: /^A service/ }));
  expect(screen.getByText(/so what it makes is in no one’s Library, and it keeps no prompt memory/)).toBeVisible();
  // Only the owner names who answers for it.
  expect(screen.queryByRole("combobox", { name: "Answers to" })).toBeNull();
  await choosePlan("Access plan", "Local only");
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  await screen.findByRole("heading", { name: "New key for Nightly job" });
  expect(accountApi.createApp).toHaveBeenCalledWith("Nightly job", { kind: "service", access_plan: "plan_local" });
});

it("lets the owner pick who a service app answers to, from the people", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("owner") });
  vi.spyOn(peopleApi, "people").mockReset().mockResolvedValue({
    people: [
      { id: "person", name: "Avery", email: null },
      { id: "sam", name: "Sam", email: null },
    ],
    access_plans: [],
  } as never);
  vi.mocked(accountApi.createApp).mockResolvedValue({ ...app, id: "svc", name: "Door cam", kind: "service" });
  vi.mocked(accountApi.mintKey).mockReset().mockResolvedValue(minted("Door cam"));
  renderApps(owner);
  await screen.findByText("Connect your first app");
  fireEvent.click(screen.getAllByRole("button", { name: "New app" })[0]);
  fireEvent.change(screen.getByLabelText("App name"), { target: { value: "Door cam" } });
  fireEvent.click(screen.getByRole("radio", { name: /^A service/ }));
  await choosePlan("Answers to", "Sam");
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  await screen.findByRole("heading", { name: "New key for Door cam" });
  expect(accountApi.createApp).toHaveBeenCalledWith("Door cam", {
    kind: "service",
    access_plan: "person",
    owner_user_id: "sam",
  });
});

it("shows a member no 'Acts as' choice and sends only the name", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("member") });
  vi.mocked(accountApi.mintKey).mockReset().mockResolvedValue(mintedKey);
  renderApps(member);
  await openNewApp("My laptop");
  expect(screen.queryByRole("radio")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  await screen.findByRole("heading", { name: "New key for My laptop" });
  expect(accountApi.createApp).toHaveBeenCalledWith("My laptop", {});
});

it("lists service apps in their own section with who answers, the plan and no prompt memory", async () => {
  const service: AccountApp = {
    ...app,
    id: "svc",
    name: "Nightly job",
    kind: "service",
    access_plan: { ...familyPlan, same_as_person: false },
    request_history: { keep: true, retention: "30d", manager_name: "Sam" },
  };
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    user: person("owner"),
    apps: [{ ...app, id: "mine", name: "Phone" }, service, { ...service, id: "chat", name: "Family chat", names_people: true }],
  });
  renderApps(owner);
  const yours = await screen.findByRole("list", { name: "Your apps" });
  const services = await screen.findByRole("list", { name: "Service apps" });
  expect(within(yours).getByRole("heading", { name: "Phone" })).toBeVisible();
  expect(within(yours).queryByText("Nightly job")).toBeNull();
  const card = within(services);
  expect(card.getByRole("heading", { name: "Nightly job" })).toBeVisible();
  expect(card.getAllByText("Answers to Sam")[0]).toBeVisible();
  expect(card.getByText("No Library or prompt memory")).toBeVisible();
  expect(card.getByText("In each person’s Library, no prompt memory")).toBeVisible();
  expect(card.getAllByText(/Access plan:/)[0]).toBeVisible();
});

it("keeps the app and finishes the key when minting fails after the one-request create", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("owner") });
  vi.mocked(accountApi.mintKey)
    .mockReset()
    .mockRejectedValueOnce(new Error("The key could not be made."))
    .mockResolvedValue(mintedKey);
  renderApps(owner);
  await openNewApp("My laptop");
  await choosePlan("Access plan", "Local only");
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Your app was created");
  expect(alert).toHaveTextContent("The key could not be made.");
  fireEvent.click(screen.getByRole("button", { name: "Retry key creation" }));
  expect(await screen.findByRole("heading", { name: "New key for My laptop" })).toBeVisible();
  expect(accountApi.createApp).toHaveBeenCalledTimes(1);
  expect(api.apps.setAccessPlan).not.toHaveBeenCalled();
  expect(accountApi.mintKey).toHaveBeenCalledTimes(2);
});

it("shows a member their plan, read-only, and never sets one", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("member") });
  vi.mocked(accountApi.mintKey).mockReset().mockResolvedValue(mintedKey);
  renderApps(member);
  await openNewApp("My laptop");
  expect(
    await screen.findByText(
      "Same as yours: Family. Chat and Images. Only the owner can change an app's access plan.",
    ),
  ).toBeVisible();
  expect(screen.queryByRole("combobox", { name: "Access plan" })).toBeNull();
  expect(api.accessPlans.list).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  await screen.findByRole("heading", { name: "New key for My laptop" });
  expect(api.apps.setAccessPlan).not.toHaveBeenCalled();
});

it.each([
  ["OpenWhispr laptop", "OpenWhispr"],
  // "My laptop" names no client, so none is picked and the generic recipe shows.
  ["My laptop", null],
])("opens the reveal for %s, with the client %s picked, and the key only in its own field", async (name, appName) => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("member") });
  vi.mocked(accountApi.createApp).mockResolvedValue({ ...app, id: "guide", name });
  vi.mocked(accountApi.mintKey).mockReset().mockResolvedValue(minted(name));
  renderApps(member);
  await openNewApp(name);
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  const dialog = within(await screen.findByRole("dialog", { name: `New key for ${name}` }));
  if (appName) {
    expect(dialog.getByRole("group", { name: `Setting up: ${appName}` })).toBeVisible();
    expect(dialog.getByRole("button", { name: appName, pressed: true })).toBeVisible();
  } else {
    expect(dialog.getByRole("group", { name: "Clients" })).toBeVisible();
    expect(dialog.queryByRole("button", { pressed: true })).toBeNull();
    expect(dialog.getByText("Any OpenAI-compatible app")).toBeVisible();
  }
  expect(dialog.getByRole("heading", { name: "Set up a client" })).toBeVisible();
  expect(dialog.getByLabelText("Your key")).toHaveValue("test-key-only");
  // The key field of the guide shows a hint, never the key.
  const guide = dialog.getByRole("heading", { name: "Set up a client" }).closest("section")!;
  expect(guide.textContent).toContain("Paste the key from above.");
  const values = [...guide.querySelectorAll("textarea")].map((field) => field.value);
  expect(values.length).toBeGreaterThan(0);
  expect(values).not.toContain("test-key-only");
  expect(guide.textContent).not.toContain("test-key-only");
  expect(dialog.getByRole("link", { name: "Connect" })).toHaveAttribute("href", expect.stringMatching(/^\/connect\/?\?app=/));
  if (appName) {
    expect(dialog.getByRole("link", { name: `Full steps for ${appName} →` })).toHaveAttribute(
      "href",
      expect.stringMatching(/^https:\/\/azizam\.dev\/docs\/connect\//),
    );
  }
  // The sticky action saves the key and closes the dialog.
  fireEvent.click(dialog.getByRole("button", { name: "I’ve saved the key" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

it.each([
  ["member", member],
  ["owner", owner],
])("uses exact-key access for a same-as-person app for %s", async (_role, viewer) => {
  const sameAsPerson: AccountApp = {
    ...app,
    id: "guide",
    name: "OpenWhispr laptop",
    access_plan: { ...familyPlan, same_as_person: true },
  };
  const key = { ...minted("OpenWhispr laptop"), id: "minted-key", app_id: "guide" };
  vi.mocked(accountApi.session)
    .mockResolvedValueOnce({ ...snapshot, user: person(viewer.role), apps: [] })
    .mockResolvedValue({ ...snapshot, user: person(viewer.role), apps: [sameAsPerson] });
  vi.mocked(accountApi.createApp).mockResolvedValue(sameAsPerson);
  vi.mocked(accountApi.mintKey).mockResolvedValue(key);
  vi.mocked(accountApi.credentialAccess).mockResolvedValue(
    accessForCredential(key.id, [
      { intent: "audio.transcriptions", capability: "transcribe", model: "house-whisper" },
    ], sameAsPerson.id),
  );
  renderApps(viewer);
  await openNewApp("OpenWhispr laptop");
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  const dialog = within(await screen.findByRole("dialog", { name: "New key for OpenWhispr laptop" }));

  expect(await dialog.findByText(/No chat model available\./)).toBeVisible();
  expect(dialog.getByDisplayValue("house-whisper")).toBeVisible();
  expect(dialog.queryByDisplayValue("house-chat")).toBeNull();
  expect(dialog.getByText(/checked against this key's access for OpenWhispr laptop/)).toBeVisible();
  expect(accountApi.credentialAccess).toHaveBeenCalledWith("minted-key");
});

it("filters one catalog model by each capability allowed on the exact key", async () => {
  const sharedApp: AccountApp = {
    ...planAccountApp,
    id: "shared-app",
    name: "OpenWhispr shared app",
  };
  const key = { ...minted("OpenWhispr shared app"), id: "capability-key", app_id: sharedApp.id };
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    user: person("owner"),
    apps: [sharedApp],
  });
  vi.mocked(accountApi.mintKey).mockResolvedValue(key);
  vi.mocked(accountApi.credentialAccess).mockResolvedValue(
    accessForCredential(key.id, [
      { intent: "audio.transcriptions", capability: "transcribe", model: "partial-alias" },
      { intent: "chat.generate", capability: "chat", model: "chat-only" },
    ], sharedApp.id),
  );
  vi.mocked(productApi.models).mockResolvedValue({
    aliases: [
      {
        id: "partial-alias",
        capability: "chat",
        capabilities: [{ capability: "chat" }, { capability: "transcribe" }],
        recommended: true,
      },
      {
        id: "chat-only",
        capability: "chat",
        capabilities: [{ capability: "chat" }],
      },
    ],
    models: [],
  } as unknown as ModelsCatalog);
  renderApps(owner);
  const appRow = within((await screen.findByRole("heading", { name: "OpenWhispr shared app" })).closest("li")!);
  fireEvent.click(appRow.getByRole("button", { name: "Add key to OpenWhispr shared app" }));
  fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Create key" }));
  const dialog = within(await screen.findByRole("dialog", { name: "New key for OpenWhispr shared app" }));

  await waitFor(() => {
    expect(dialog.getAllByLabelText("Model").map((field) => (field as HTMLTextAreaElement).value)).toEqual([
      "partial-alias",
      "chat-only",
    ]);
  });
  expect(accountApi.credentialAccess).toHaveBeenCalledWith("capability-key");
});

it("hides cached model suggestions after a key-access refetch fails, then restores them on retry", async () => {
  const sharedApp: AccountApp = {
    ...planAccountApp,
    id: "shared-app",
    name: "OpenWhispr shared app",
  };
  const key = { ...minted("OpenWhispr shared app"), id: "refresh-key", app_id: sharedApp.id };
  const allowed = accessForCredential(key.id, [
    { intent: "chat.generate", capability: "chat", model: "house-chat" },
    { intent: "audio.transcriptions", capability: "transcribe", model: "house-whisper" },
  ], sharedApp.id);
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    user: person("owner"),
    apps: [sharedApp],
  });
  vi.mocked(accountApi.mintKey).mockResolvedValue(key);
  vi.mocked(accountApi.credentialAccess)
    .mockRejectedValueOnce(new Error("access unavailable"))
    .mockResolvedValue(allowed);
  const client = renderApps(owner);
  client.setQueryData(queryKeys.credentialAccess(key.id), allowed);
  const row = within((await screen.findByRole("heading", { name: "OpenWhispr shared app" })).closest("li")!);
  fireEvent.click(row.getByRole("button", { name: "Add key to OpenWhispr shared app" }));
  fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Create key" }));
  const dialog = within(await screen.findByRole("dialog", { name: "New key for OpenWhispr shared app" }));

  expect(await dialog.findByText(/We couldn't check this key's access/)).toBeVisible();
  expect(await dialog.findByText(/No chat model available\./)).toBeVisible();
  expect(dialog.queryByDisplayValue("house-chat")).toBeNull();
  fireEvent.click(dialog.getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(accountApi.credentialAccess).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(dialog.getByDisplayValue("house-chat")).toBeVisible());
});

it("hides stale model suggestions when the catalog refetch fails, then restores them on retry", async () => {
  const key = { ...minted("My laptop"), id: "catalog-key", app_id: app.id };
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, apps: [{ ...app }] });
  vi.mocked(accountApi.mintKey).mockResolvedValue(key);
  vi.mocked(productApi.models)
    .mockRejectedValueOnce(new Error("catalog unavailable"))
    .mockResolvedValue(catalog);
  const client = renderApps(member);
  client.setQueryData(["models", "catalog"], catalog);
  const row = within((await screen.findByRole("heading", { name: "My laptop" })).closest("li")!);
  fireEvent.click(row.getByRole("button", { name: "Add key to My laptop" }));
  fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Create key" }));
  const dialog = within(await screen.findByRole("dialog", { name: "New key for My laptop" }));

  expect(await dialog.findByText(/We couldn't load the model catalog/)).toBeVisible();
  expect(await dialog.findByText(/No chat model available\./)).toBeVisible();
  expect(dialog.queryByDisplayValue("house-chat")).toBeNull();
  fireEvent.click(dialog.getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(productApi.models).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(dialog.getByDisplayValue("house-chat")).toBeVisible());
});

it("puts each missing model in its own row, and tells a member to ask the person who set up the gateway", async () => {
  vi.mocked(productApi.models).mockResolvedValue({ aliases: [], models: [] } as unknown as ModelsCatalog);
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("member") });
  vi.mocked(accountApi.createApp).mockResolvedValue({ ...app, id: "guide", name: "OpenWhispr laptop" });
  vi.mocked(accountApi.mintKey).mockReset().mockResolvedValue(minted("OpenWhispr laptop"));
  renderApps(member);
  await openNewApp("OpenWhispr laptop");
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  const dialog = within(await screen.findByRole("dialog", { name: "New key for OpenWhispr laptop" }));
  expect(await dialog.findByText(/No transcription model available\./)).toBeVisible();
  expect(dialog.getByText(/No chat model available\./)).toBeVisible();
  expect(
    dialog.getAllByText(/Ask the person who set up this gateway to add one\./),
  ).toHaveLength(2);
  expect(dialog.queryByRole("link", { name: "Models" })).toBeNull();
});

it("gives an owner 'Change access plan' that sets the plan and refreshes", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    user: person("owner"),
    apps: [planAccountApp],
  });
  renderApps(owner);
  await screen.findByRole("heading", { name: "Guide app" });
  openMenu("Guide app");
  fireEvent.click(await screen.findByRole("menuitem", { name: "Change access plan" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Access plan for Guide app" }));
  expect(dialog.getByRole("combobox", { name: "Access plan" })).toHaveTextContent("Same as you (Family)");
  await choosePlan("Access plan", "Local only");
  expect(dialog.getByText("Local only. Chat. No paid models.")).toBeVisible();
  const sessionCalls = vi.mocked(accountApi.session).mock.calls.length;
  fireEvent.click(dialog.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(api.apps.setAccessPlan).toHaveBeenCalledWith("planned-app", "plan_local"));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await waitFor(() =>
    expect(vi.mocked(accountApi.session).mock.calls.length).toBeGreaterThan(sessionCalls),
  );
});

it("keeps the change-access dialog open with the error when saving fails", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    user: person("owner"),
    apps: [planAccountApp],
  });
  vi.mocked(api.apps.setAccessPlan).mockRejectedValue(new Error("Only the owner can do that."));
  renderApps(owner);
  await screen.findByRole("heading", { name: "Guide app" });
  openMenu("Guide app");
  fireEvent.click(await screen.findByRole("menuitem", { name: "Change access plan" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Access plan for Guide app" }));
  fireEvent.click(dialog.getByRole("button", { name: "Save" }));
  expect(await dialog.findByRole("alert")).toHaveTextContent("Only the owner can do that.");
});

it("does not offer 'Change access plan' to a member", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    user: person("member"),
    apps: [planAccountApp],
  });
  renderApps(member);
  await screen.findByRole("heading", { name: "Guide app" });
  openMenu("Guide app");
  await screen.findByRole("menuitem", { name: "Create another key" });
  expect(screen.queryByRole("menuitem", { name: "Change access plan" })).toBeNull();
});

it("offers an administrator no way to enable or trust an address on an App, but lets them rename their own", async () => {
  // The page lists the signed-in person's own Apps. Re-enabling and trusted addresses on
  // other people's Apps (the owner's included) answer 403 for an administrator, so
  // neither may appear here. Renaming goes through the person's own routes (/me/api), which
  // accept any signed-in person for their own apps and keys.
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    user: person("admin"),
    apps: [planAccountApp],
  });
  renderApps({ ...owner, name: "Helper", role: "admin" });
  await screen.findByRole("heading", { name: "Guide app" });
  openMenu("Guide app");
  await screen.findByRole("menuitem", { name: "Create another key" });
  for (const name of [/enable/i, /trusted address/i, /undo/i]) {
    expect(screen.queryByRole("menuitem", { name })).toBeNull();
  }
  expect(screen.getByRole("menuitem", { name: "Rename app" })).toBeVisible();
});

it("retains a rejected new app's name and access plan for a safe retry", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("owner") });
  vi.mocked(accountApi.createApp).mockRejectedValueOnce(new Error("That app name is already in use."));
  vi.mocked(accountApi.mintKey).mockResolvedValue(mintedKey);
  renderApps(owner);
  await openNewApp("   ");
  expect(screen.getByRole("button", { name: "Create app and key" })).toBeDisabled();
  expect(accountApi.createApp).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText("App name"), { target: { value: "  My laptop  " } });
  await choosePlan("Access plan", "Local only");
  fireEvent.click(screen.getByRole("button", { name: "Create app and key" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("That app name is already in use.");
  expect(screen.getByRole("alert")).not.toHaveTextContent("Your app was created");
  expect(screen.getByLabelText("App name")).toHaveValue("  My laptop  ");
  expect(screen.getByRole("combobox", { name: "Access plan" })).toHaveTextContent("Local only");
  expect(api.apps.setAccessPlan).not.toHaveBeenCalled();
  expect(accountApi.mintKey).not.toHaveBeenCalled();
  const retry = screen.getByRole("button", { name: "Create app and key" });
  await waitFor(() => expect(retry).toBeEnabled());
  fireEvent.click(retry);
  expect(await screen.findByRole("heading", { name: "New key for My laptop" })).toBeVisible();
  const sent = { kind: "personal", access_plan: "plan_local" };
  expect(vi.mocked(accountApi.createApp).mock.calls).toEqual([["My laptop", sent], ["My laptop", sent]]);
  expect(api.apps.setAccessPlan).not.toHaveBeenCalled();
  expect(accountApi.mintKey).toHaveBeenCalledTimes(1);
});


it("groups each app with its own keys under its name, and an app with none shows only Add key", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [twoKeys, { ...app, id: "phone", name: "Phone" }],
  });
  renderApps(member);
  const list = await screen.findByRole("list", { name: "Your apps" });
  // Each app is one direct item of the list; its keys are a nested list inside it.
  const [laptop, phone] = Array.from(list.children) as HTMLElement[];
  expect(within(laptop).getByRole("heading", { name: "My laptop" })).toBeVisible();
  expect(
    within(within(laptop).getByRole("list", { name: "Keys for My laptop" })).getAllByRole("listitem"),
  ).toHaveLength(2);
  expect(within(phone).getByText("0 keys")).toBeVisible();
  expect(within(phone).getByRole("button", { name: "Add key to Phone" })).toBeVisible();
  expect(within(phone).queryByRole("list", { name: /^Keys for/ })).toBeNull();
});

it("folds the keys a page made for a sign-in into one line, and still lets each be revoked", async () => {
  const [first, second] = twoKeys.credentials;
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [{ ...twoKeys, credentials: [first, { ...second, id: "s1", display_name: "Try session", session_bound: true }, { ...second, id: "s2", display_name: "Library session", session_bound: true }, { ...second, id: "s3", display_name: "Old one", session_bound: true, cutover: "keep" }] }],
  });
  renderApps(member);
  // A key that still needs the person's decision is never folded away.
  expect(within(await screen.findByRole("list", { name: "Keys for My laptop" })).getAllByRole("listitem")).toHaveLength(2);
  const line = screen.getByText(/2 temporary keys, each ends with its sign-in/);
  expect(screen.getAllByText("Try session")[0]).not.toBeVisible();
  fireEvent.click(line);
  const temporary = within(screen.getByRole("list", { name: "Temporary keys for My laptop" }));
  expect(temporary.getAllByRole("button", { name: /^Revoke key/ })).toHaveLength(2);
  fireEvent.click(temporary.getByRole("button", { name: "Revoke key Library session" }));
  const dialog = await screen.findByRole("dialog");
  expect(dialog).toHaveTextContent("Library session");
  fireEvent.click(within(dialog).getByRole("button", { name: /revoke/i }));
  await waitFor(() => expect(vi.mocked(accountApi.revokeKey).mock.calls[0]?.[0]).toBe("s2"));
});

it("names a second key of an app Key 2 when the app's own name is already a key's name", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [{ ...app, credentials: [{ ...twoKeys.credentials[0], display_name: "My laptop" } as Credential] }],
  });
  vi.mocked(accountApi.mintKey).mockResolvedValue(mintedKey);
  renderApps(member);
  await screen.findByRole("heading", { name: "My laptop" });
  openMenu("My laptop");
  fireEvent.click(await screen.findByRole("menuitem", { name: "Create another key" }));
  await screen.findByRole("heading", { name: "New key for My laptop" });
  expect(accountApi.mintKey).toHaveBeenCalledWith("saved-app", "Key 2");
});

it("marks Revoke destructive at rest, on the key row and in the app's menu", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({
    ...snapshot,
    apps: [{ ...app, credentials: [{ ...twoKeys.credentials[0], display_name: "Laptop" } as Credential] }],
  });
  renderApps(member);
  await screen.findByRole("heading", { name: "My laptop" });
  expect(screen.getByRole("button", { name: "Revoke key Laptop" })).toHaveClass("text-destructive!");
  openMenu("My laptop");
  expect(await screen.findByRole("menuitem", { name: "Revoke keys" })).toHaveAttribute(
    "data-variant",
    "destructive",
  );
});

const serviceCard: AccountApp = {
  ...app,
  id: "svc-menu",
  name: "Door camera",
  kind: "service",
  access_plan: { ...familyPlan, same_as_person: true },
  request_history: { keep: false, retention: "30d", manager_name: "Avery" },
};

it("gives only the owner 'Change who it answers to…' on a service app, and opens the handover dialog", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("owner"), apps: [serviceCard] });
  vi.spyOn(peopleApi, "people").mockReset().mockResolvedValue({
    people: [{ id: "sam", name: "Sam", email: null, plan_id: "chat", plan_name: "Chat only", disabled: false }],
    access_plans: [],
  } as never);
  renderApps(owner);
  await screen.findByRole("heading", { name: "Door camera" });
  openMenu("Door camera");
  fireEvent.click(await screen.findByRole("menuitem", { name: "Change who it answers to…" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Who does Door camera answer to?" }));
  await choosePlan("Answers to", "Sam");
  expect(dialog.getByText("Door camera will run under Sam's plan: Chat only.")).toBeVisible();
});

it("offers an administrator no way to change who a service app answers to", async () => {
  vi.mocked(accountApi.session).mockResolvedValue({ ...snapshot, user: person("admin"), apps: [serviceCard] });
  renderApps({ ...owner, role: "admin" });
  await screen.findByRole("heading", { name: "Door camera" });
  openMenu("Door camera");
  await screen.findByRole("menuitem", { name: "Remove app" });
  expect(screen.queryByRole("menuitem", { name: "Change who it answers to…" })).toBeNull();
});
