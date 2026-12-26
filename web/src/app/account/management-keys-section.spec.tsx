import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ManagementKeysSection } from "./management-keys-section";
import { ViewerContext } from "@/components/shell/session";
import { requestReauth } from "@/lib/reauth";
import { toast } from "@/lib/toast";

vi.mock("@/lib/reauth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/reauth")>()),
  requestReauth: vi.fn(),
}));
vi.mock("@/lib/toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/toast")>()),
  toast: { success: vi.fn(), error: vi.fn() },
}));

// The real account client talks to a small fake gateway, so the request shapes and the step-up retry are the real ones.
const NOW = Math.floor(Date.now() / 1000);
type Key = {
  id: string;
  display_name: string;
  prefix: string;
  access: "manage" | "read" | "apps";
  created_at: number;
  expires_at: number | null;
  revoked_at: number | null;
  last_used_at: number | null;
  active: boolean;
};
const buildAgent: Key = {
  id: "mk-1",
  display_name: "Build agent",
  prefix: "opk_mgmt_aaaa",
  access: "manage",
  created_at: NOW - 3600,
  expires_at: NOW + 86400 * 80,
  revoked_at: null,
  last_used_at: NOW - 120,
  active: true,
};
const looker: Key = { ...buildAgent, id: "mk-2", display_name: "Dashboard watcher", access: "read", last_used_at: null };

type Sent = { path: string; method: string; body: unknown };
let keys: Key[];
let sent: Sent[];
let mintReplies: { status: number; body: unknown }[];

beforeEach(() => {
  keys = [{ ...buildAgent }];
  sent = [];
  mintReplies = [];
  vi.mocked(requestReauth).mockReset();
  vi.mocked(toast.error).mockReset();
  vi.mocked(toast.success).mockReset();
  // Radix Select and radio need these browser calls, which jsdom lacks.
  Element.prototype.hasPointerCapture = () => false;
  Element.prototype.releasePointerCapture = () => {};
  Element.prototype.scrollIntoView = () => {};
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const method = init?.method ?? "GET";
      const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
      if (path === "/me/api/session") return json(200, { csrf_token: "csrf-1", apps: [] });
      sent.push({ path, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      if (path === "/me/api/management-keys" && method === "GET") return json(200, { keys });
      if (path === "/me/api/management-keys" && method === "POST")
      {
        const reply = mintReplies.shift() ?? { status: 500, body: {} };
        return json(reply.status, reply.body);
      }
      if (path.startsWith("/me/api/management-keys/") && method === "PATCH") {
        const target = keys.find((key) => key.id === decodeURIComponent(path.split("/").pop() ?? ""))!;
        Object.assign(target, { expires_at: null });
        return json(200, { credential: target });
      }
      if (path.startsWith("/me/api/management-keys/") && method === "DELETE") {
        const id = decodeURIComponent(path.split("/").pop() ?? "");
        const target = keys.find((key) => key.id === id);
        if (!target) return json(404, { error: { code: "credential_not_found", message: "No such management key." } });
        Object.assign(target, { active: false, revoked_at: NOW });
        return json(200, { credential: target });
      }
      return json(404, {});
    }),
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

let lastClient: QueryClient;
function renderSection(role = "owner") {
  const client = lastClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ViewerContext.Provider value={{ authenticated: true, name: "Ada", email: null, role, admin: role !== "member" }}>
        <ManagementKeysSection />
      </ViewerContext.Provider>
    </QueryClientProvider>,
  );
}
const mintedReply = (over: Partial<Key> = {}) => ({
  status: 201,
  body: {
    credential: { ...buildAgent, id: "mk-new", display_name: "Nightly job", api_key: "opk_mgmt_SECRET-VALUE-FOR-TEST", ...over },
  },
});
const mintCalls = () => sent.filter((call) => call.method === "POST");

async function makeKey(user: ReturnType<typeof userEvent.setup>, name: string) {
  await user.click(await screen.findByRole("button", { name: "Make a key" }));
  const dialog = await screen.findByRole("dialog", { name: "Make a management key" });
  await user.type(within(dialog).getByRole("textbox", { name: "Key name" }), name);
  return dialog;
}

describe("Management keys on your settings", () => {
  it("lists a person's keys with access, expiry and last use, and says so when there are none", async () => {
    keys = [{ ...buildAgent }, { ...looker }];
    renderSection();
    expect(await screen.findByText("Build agent")).toBeVisible();
    expect(screen.getByText("Dashboard watcher")).toBeVisible();
    const row = screen.getByText("Build agent").closest("[data-slot=setting-row]") as HTMLElement;
    expect(row).toHaveTextContent("Manage");
    expect(row).toHaveTextContent("Expires");
    expect(row).toHaveTextContent("Last used 2m ago");
    // A key that has never been used says so.
    const watcherRow = screen.getByText("Dashboard watcher").closest("[data-slot=setting-row]") as HTMLElement;
    expect(watcherRow).toHaveTextContent("Read only");
    expect(watcherRow).toHaveTextContent("Last used never");
    cleanup();
    keys = [];
    renderSection();
    expect(await screen.findByText("No management keys yet")).toBeVisible();
    expect(screen.getByRole("link", { name: "See every action" })).toHaveAttribute("href", "/docs#your-account");
  });

  it("makes a key, shows the secret once with a copy button, then lists it", async () => {
    const user = userEvent.setup();
    mintReplies = [mintedReply()];
    renderSection();
    const form = await makeKey(user, "Nightly job");
    // Manage is the default access and 90 days the default expiry.
    expect(within(form).getByRole("radio", { name: /Manage/ })).toBeChecked();
    expect(within(form).getByRole("combobox", { name: "Lasts for" })).toHaveTextContent("90 days");
    keys = [{ ...buildAgent }, { ...buildAgent, id: "mk-new", display_name: "Nightly job" }];
    await user.click(within(form).getByRole("button", { name: "Make key" }));

    const reveal = await screen.findByRole("dialog", { name: "Your new key" });
    expect(mintCalls()).toEqual([
      { path: "/me/api/management-keys", method: "POST", body: { name: "Nightly job", access: "manage", expires_in_days: 90 } },
    ]);
    expect(within(reveal).getByRole("textbox", { name: "Management key" })).toHaveValue("opk_mgmt_SECRET-VALUE-FOR-TEST");
    expect(within(reveal).getByRole("button", { name: /Copy/ })).toBeVisible();
    expect(reveal).toHaveTextContent("You can’t view it again after closing this step.");

    await user.click(within(reveal).getByRole("button", { name: "I’ve saved it" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByDisplayValue("opk_mgmt_SECRET-VALUE-FOR-TEST")).toBeNull();
    expect(document.body).not.toHaveTextContent("SECRET-VALUE-FOR-TEST");
    // The secret is not kept in the mutation cache once it has been saved.
    await waitFor(() => expect(JSON.stringify(lastClient.getMutationCache().getAll().map((m) => m.state.data))).not.toContain("SECRET-VALUE"));
    expect(await screen.findByText("Nightly job")).toBeVisible();
  });

  it("does not close the secret on Escape; only saving it does", async () => {
    const user = userEvent.setup();
    mintReplies = [mintedReply()];
    renderSection();
    const form = await makeKey(user, "Nightly job");
    await user.click(within(form).getByRole("button", { name: "Make key" }));
    await screen.findByRole("dialog", { name: "Your new key" });
    await user.keyboard("{Escape}");
    expect(screen.getByRole("dialog", { name: "Your new key" })).toBeVisible();
  });

  it("sends the Read only access and the chosen expiry from the pick-list", async () => {
    const user = userEvent.setup();
    mintReplies = [mintedReply({ access: "read" })];
    renderSection();
    const form = await makeKey(user, "Watcher");
    expect(within(form).getByText("Can look at things, but can’t change anything.")).toBeVisible();
    expect(within(form).getByText("Can do everything you can do in this dashboard.")).toBeVisible();
    await user.click(within(form).getByRole("radio", { name: /Read only/ }));
    await user.click(within(form).getByRole("combobox", { name: "Lasts for" }));
    await user.click(await screen.findByRole("option", { name: "1 year" }));
    await user.click(within(form).getByRole("button", { name: "Make key" }));
    await screen.findByRole("dialog", { name: "Your new key" });
    expect(mintCalls()[0].body).toEqual({ name: "Watcher", access: "read", expires_in_days: 366 });
    expect(screen.getByRole("dialog", { name: "Your new key" })).toHaveTextContent("Read only");
  });

  it("makes a key that lasts until it is revoked, only when the person picks that", async () => {
    const user = userEvent.setup();
    mintReplies = [mintedReply({ expires_at: null })];
    renderSection();
    const form = await makeKey(user, "Agent");
    await user.click(within(form).getByRole("combobox", { name: "Lasts for" }));
    await user.click(await screen.findByRole("option", { name: "Until you revoke it" }));
    expect(form).toHaveTextContent("It never expires. Anyone who gets hold of it can use it until you revoke it here.");
    await user.click(within(form).getByRole("button", { name: "Make key" }));
    await screen.findByRole("dialog", { name: "Your new key" });
    expect(mintCalls()[0].body).toEqual({ name: "Agent", access: "manage", expires_in_days: "never" });
  });

  it("changes how long a key lasts without a new key", async () => {
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole("button", { name: "Change expiry of Build agent" }));
    const form = await screen.findByRole("dialog", { name: "Change expiry of “Build agent”" });
    await user.click(within(form).getByRole("combobox", { name: "Lasts for" }));
    await user.click(await screen.findByRole("option", { name: "Until you revoke it" }));
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(sent.filter((call) => call.method === "PATCH")).toEqual([
      { path: "/me/api/management-keys/mk-1", method: "PATCH", body: { expires_in_days: "never" } },
    ]);
    const row = (await screen.findByText("Build agent")).closest("[data-slot=setting-row]") as HTMLElement;
    await waitFor(() => expect(row).toHaveTextContent("Never expires"));
  });

  it("says what a key for new apps can and can’t do before the owner makes one", async () => {
    const user = userEvent.setup();
    mintReplies = [mintedReply({ access: "apps" })];
    renderSection();
    const form = await makeKey(user, "Setup agent");
    expect(within(form).queryByRole("list")).toBeNull();
    await user.click(within(form).getByRole("radio", { name: /Set up new apps/ }));
    expect(within(form).getByRole("list", { name: "This key can" })).toHaveTextContent("Make service apps");
    const cannot = within(form).getByRole("list", { name: "This key can’t" });
    expect(cannot).toHaveTextContent("See your Library, chats, people, settings or other apps");
    expect(cannot).toHaveTextContent("Add keys or addresses to an app after you change that app or its access plan");
    expect(cannot).toHaveTextContent("Make another management key");
    const note = within(form).getByText(/Before you give that app more access, revoke those keys/);
    expect(note).toHaveTextContent("It can make a new key for its apps at any time, and read what those apps made.");
    expect(note).toHaveTextContent("Revoke it when setup is done.");
    await user.click(within(form).getByRole("button", { name: "Make key" }));
    expect(await screen.findByRole("dialog", { name: "Your new key" })).toHaveTextContent("Set up new apps");
    expect(mintCalls()[0].body).toEqual({ name: "Setup agent", access: "apps", expires_in_days: 90 });
  });

  it("offers a key for new apps to the owner only", async () => {
    const user = userEvent.setup();
    renderSection("member");
    const form = await makeKey(user, "Setup agent");
    expect(within(form).getAllByRole("radio")).toHaveLength(2);
    expect(within(form).queryByRole("radio", { name: /Set up new apps/ })).toBeNull();
  });

  it("says that the apps keep working when a key that made them is revoked", async () => {
    keys = [{ ...buildAgent, access: "apps" }];
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole("button", { name: "Revoke Build agent" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent("The apps it made keep working.");
  });

  it("asks the person to confirm it is them when the sign-in is old, then makes the key", async () => {
    const user = userEvent.setup();
    vi.mocked(requestReauth).mockResolvedValue(true);
    mintReplies = [
      {
        status: 401,
        body: {
          error: {
            code: "reauth_required",
            message: "Confirm it is you to continue.",
            reauth: { methods: ["password"], window_seconds: 900, oidc_url: "/login?reauth=1" },
          },
        },
      },
      mintedReply(),
    ];
    renderSection();
    const form = await makeKey(user, "Nightly job");
    await user.click(within(form).getByRole("button", { name: "Make key" }));
    await screen.findByRole("dialog", { name: "Your new key" });
    expect(requestReauth).toHaveBeenCalledTimes(1);
    expect(mintCalls()).toHaveLength(2);
  });

  it("names the problem and keeps the form when the person cancels the confirm prompt", async () => {
    const user = userEvent.setup();
    vi.mocked(requestReauth).mockResolvedValue(false);
    mintReplies = [
      {
        status: 401,
        body: { error: { code: "reauth_required", message: "x", reauth: { methods: ["password"] } } },
      },
    ];
    renderSection();
    const form = await makeKey(user, "Nightly job");
    await user.click(within(form).getByRole("button", { name: "Make key" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent("Confirm it’s you to make, change or end a key.");
    expect(mintCalls()).toHaveLength(1);
    expect(within(form).getByRole("textbox", { name: "Key name" })).toHaveValue("Nightly job");
  });

  it("shows a named message when the gateway refuses, and does not show a secret", async () => {
    const user = userEvent.setup();
    mintReplies = [
      { status: 403, body: { error: { code: "key_cannot_make_keys", message: "A key cannot make a key." } } },
    ];
    renderSection();
    const form = await makeKey(user, "Nightly job");
    await user.click(within(form).getByRole("button", { name: "Make key" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent(
      "A key can’t make keys. Sign in to the dashboard to make one.",
    );
    expect(screen.queryByRole("dialog", { name: "Your new key" })).toBeNull();
  });

  it("shows the gateway's own plain message for other refusals", async () => {
    const user = userEvent.setup();
    mintReplies = [
      { status: 400, body: { error: { code: "invalid_management_key", message: "A key lasts between 1 and 366 days." } } },
    ];
    renderSection();
    const form = await makeKey(user, "Nightly job");
    await user.click(within(form).getByRole("button", { name: "Make key" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent("A key lasts between 1 and 366 days.");
  });

  it("will not make a key without a name", async () => {
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole("button", { name: "Make a key" }));
    const form = await screen.findByRole("dialog", { name: "Make a management key" });
    expect(within(form).getByRole("button", { name: "Make key" })).toBeDisabled();
  });

  it("asks before revoking, then revokes and marks the key ended", async () => {
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole("button", { name: "Revoke Build agent" }));
    const confirm = await screen.findByRole("alertdialog").catch(() => screen.getByRole("dialog"));
    expect(confirm).toHaveTextContent("Anything using this key stops working right away.");
    expect(sent.filter((call) => call.method === "DELETE")).toHaveLength(0);
    await user.click(within(confirm).getByRole("button", { name: "Revoke key" }));
    await waitFor(() => expect(sent.filter((call) => call.method === "DELETE")).toHaveLength(1));
    expect(sent.find((call) => call.method === "DELETE")?.path).toBe("/me/api/management-keys/mk-1");
    expect(await screen.findByText("Revoked")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Revoke Build agent" })).toBeNull();
    expect(toast.success).toHaveBeenCalledWith("Revoked “Build agent”.");
  });

  it("does not revoke when the person cancels the question", async () => {
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole("button", { name: "Revoke Build agent" }));
    const confirm = await screen.findByRole("alertdialog").catch(() => screen.getByRole("dialog"));
    await user.click(within(confirm).getByRole("button", { name: "Cancel" }));
    expect(sent.filter((call) => call.method === "DELETE")).toHaveLength(0);
    expect(screen.getByRole("button", { name: "Revoke Build agent" })).toBeVisible();
  });

  it("names the failure when a revoke is refused", async () => {
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole("button", { name: "Revoke Build agent" }));
    const confirm = await screen.findByRole("alertdialog").catch(() => screen.getByRole("dialog"));
    keys = []; // the key vanished: the gateway answers 404
    await user.click(within(confirm).getByRole("button", { name: "Revoke key" }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("That key is already gone. Refresh the list."));
  });
});
