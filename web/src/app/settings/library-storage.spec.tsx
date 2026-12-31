import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ role: "owner", success: vi.fn() }));
vi.mock("@/components/shell/session", () => ({
  useViewer: () => ({ role: mocks.role }),
}));
vi.mock("@/lib/toast", () => ({
  toast: { success: mocks.success, error: vi.fn() },
}));

import { resetSessionCache } from "@/lib/api";
import type {
  ConnectedLibraryStorage,
  LibraryStorageView,
} from "@/lib/library-storage";
import { LibraryStorageSection } from "./library-storage";

const PATH = "/admin/api/operator/library-storage";

const connected = (
  overrides: Partial<ConnectedLibraryStorage> = {},
): ConnectedLibraryStorage => ({
  address: "https://s3.example.com",
  bucket: "azizam",
  folder: "library",
  region: "us-east-1",
  state: "ok",
  since: null,
  message: null,
  copied: { files: 5581, bytes: 44_000_000_000 },
  to_copy: { files: 0, bytes: 0 },
  only_there: { files: 0, bytes: 0 },
  too_large: 0,
  unreadable: 0,
  ...overrides,
});

const view = (
  storage: ConnectedLibraryStorage | null,
  revision = "7",
): LibraryStorageView => ({
  revision,
  here: { path: "/srv/library", files: 5581, bytes: 44_000_000_000 },
  storage,
});

type Sent = {
  method: string;
  path: string;
  body: unknown;
  headers: Headers;
};
let sent: Sent[];
let current: LibraryStorageView;
let put: () => Response;
let remove: () => Response;

beforeEach(() => {
  mocks.role = "owner";
  mocks.success.mockClear();
  sent = [];
  current = view(null);
  put = () => Response.json(view(connected(), "8"));
  remove = () => Response.json(view(null, "9"));
  resetSessionCache();
  Element.prototype.hasPointerCapture ??= () => false;
  Element.prototype.releasePointerCapture ??= () => {};
  Element.prototype.scrollIntoView ??= () => {};
  vi.stubGlobal(
    "fetch",
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const method = init?.method ?? "GET";
      if (path === "/admin/api/session")
        return Response.json({ actor: { csrf_token: "csrf-1" } });
      sent.push({
        method,
        path,
        body:
          typeof init?.body === "string" ? JSON.parse(init.body) : undefined,
        headers: new Headers(init?.headers),
      });
      if (method === "PUT") return put();
      if (method === "DELETE") return remove();
      return Response.json(current);
    },
  );
});
afterEach(() => {
  cleanup();
  resetSessionCache();
  vi.unstubAllGlobals();
});

function mount() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const shown = render(
    <QueryClientProvider client={client}>
      <LibraryStorageSection />
    </QueryClientProvider>,
  );
  return { ...shown, client };
}

async function openForm(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: "Connect" }));
  return screen.findByRole("dialog");
}

async function fillForm(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText(/^Address/), "https://s3.example.com");
  await user.type(screen.getByLabelText(/^Bucket/), "azizam");
  await user.type(screen.getByLabelText(/^Access key/), "access-1");
  await user.type(screen.getByLabelText(/^Secret key/), "secret-1");
}

describe("where files are kept", () => {
  it("shows this computer and offers to connect storage", async () => {
    const user = userEvent.setup();
    mount();
    expect(
      await screen.findByRole("heading", { name: "Where files are kept" }),
    ).toBeVisible();
    expect(await screen.findByText("This computer")).toBeVisible();
    expect(screen.getByText("5,581 files, 44 GB")).toBeVisible();
    expect(screen.getByText("/srv/library")).toBeVisible();
    expect(
      screen.getByText(
        "Keep a second copy of every Library file on storage you choose, such as a NAS or a cloud bucket. Everything also stays on this computer.",
      ),
    ).toBeVisible();

    const dialog = await openForm(user);
    expect(
      within(dialog).getByText(
        "Works with S3-compatible storage such as Garage, SeaweedFS, Backblaze B2, Cloudflare R2 and Amazon S3.",
      ),
    ).toBeVisible();
    expect(
      within(dialog).getByText(
        "Leave empty unless your storage asks for one",
      ),
    ).toBeVisible();
    const secret = within(dialog).getByLabelText(/^Secret key/);
    expect(secret).toHaveAttribute("type", "password");
    expect(secret).toHaveAttribute("autocomplete", "off");
    const submit = within(dialog).getByRole("button", {
      name: "Test and connect",
    });
    expect(submit).toBeDisabled();
    await fillForm(user);
    expect(submit).toBeEnabled();
  });

  it("tests and connects, sending the revision and clearing the keys", async () => {
    const user = userEvent.setup();
    const { container } = mount();
    await openForm(user);
    await fillForm(user);
    await user.click(screen.getByRole("button", { name: "Test and connect" }));

    expect(await screen.findByText("All files copied")).toBeVisible();
    expect(screen.getByText(/s3\.example\.com · azizam/)).toBeVisible();
    const request = sent.find((call) => call.method === "PUT")!;
    expect(request.path).toBe(PATH);
    expect(request.headers.get("if-match")).toBe("7");
    expect(request.headers.get("x-azizam-csrf")).toBe("csrf-1");
    expect(request.body).toEqual({
      address: "https://s3.example.com",
      bucket: "azizam",
      folder: "",
      region: "",
      access_key_id: "access-1",
      secret_access_key: "secret-1",
    });
    expect(mocks.success).toHaveBeenCalledWith("Storage connected.");
    expect(container.querySelector("[aria-live]")).toHaveTextContent(
      "Storage connected.",
    );
    // The keys are gone from the form when it opens again.
    await user.click(screen.getByRole("button", { name: "Change keys" }));
    expect(await screen.findByLabelText(/^Address/)).toHaveValue(
      "https://s3.example.com",
    );
    expect(screen.getByLabelText(/^Bucket/)).toHaveValue("azizam");
    expect(screen.getByLabelText(/^Folder/)).toHaveValue("library");
    expect(screen.getByLabelText(/^Region/)).toHaveValue("us-east-1");
    expect(screen.getByLabelText(/^Access key/)).toHaveValue("");
    expect(screen.getByLabelText(/^Secret key/)).toHaveValue("");
  });

  it("shows a refusal next to the form and keeps what was typed", async () => {
    put = () =>
      Response.json(
        {
          error: {
            code: "library_storage_refused",
            message: "The storage refused those keys.",
          },
        },
        { status: 502 },
      );
    const user = userEvent.setup();
    mount();
    const dialog = await openForm(user);
    await fillForm(user);
    await user.click(
      within(dialog).getByRole("button", { name: "Test and connect" }),
    );
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "The storage refused those keys.",
    );
    expect(within(dialog).getByLabelText(/^Address/)).toHaveValue(
      "https://s3.example.com",
    );
    expect(within(dialog).getByLabelText(/^Secret key/)).toHaveValue(
      "secret-1",
    );
    expect(mocks.success).not.toHaveBeenCalled();
  });

  it("shows work left with a progress bar", async () => {
    current = view(
      connected({
        copied: { files: 5169, bytes: 41_000_000_000 },
        to_copy: { files: 412, bytes: 3_000_000_000 },
      }),
    );
    mount();
    expect(
      await screen.findByText("3 GB still to copy (412 files)"),
    ).toBeVisible();
    const bar = screen.getByRole("progressbar", {
      name: "Copying files to your storage",
    });
    expect(bar).toHaveAttribute("aria-valuenow", "93");
  });

  it("shows the server's message, since when, and that new files are safe", async () => {
    const since = new Date();
    since.setHours(14, 10, 0, 0);
    current = view(
      connected({
        state: "unreachable",
        since: Math.floor(since.getTime() / 1000),
        message: "Your storage does not answer.",
        too_large: 2,
        unreadable: 1,
      }),
    );
    mount();
    expect(
      await screen.findByText("Your storage does not answer."),
    ).toBeVisible();
    expect(
      screen.getByText(/Since 2:10 PM\. New files are safe on this computer\./),
    ).toBeVisible();
    expect(
      screen.getByText(
        "2 files are too large to copy and stay only on this computer.",
      ),
    ).toBeVisible();
    expect(
      screen.getByText("1 file is damaged and is not copied."),
    ).toBeVisible();
  });

  it("sends the revision the person saw, also when the list refreshes behind the question", async () => {
    current = view(connected());
    const user = userEvent.setup();
    const { client } = mount();
    await user.click(
      await screen.findByRole("button", { name: "Disconnect" }),
    );
    const dialog = await screen.findByRole("dialog");
    current = view(connected({ bucket: "chosen-elsewhere" }), "8");
    await client.refetchQueries();
    await user.click(
      within(dialog).getByRole("button", { name: "Disconnect" }),
    );
    await waitFor(() =>
      expect(sent.some((call) => call.method === "DELETE")).toBe(true),
    );
    expect(
      sent.find((call) => call.method === "DELETE")!.headers.get("If-Match"),
    ).toBe("7");
  });

  it("disconnects only after asking, and says nothing is deleted", async () => {
    current = view(connected());
    const user = userEvent.setup();
    mount();
    await user.click(
      await screen.findByRole("button", { name: "Disconnect" }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(
        "Azizam stops copying files to this storage. Nothing is deleted here or there.",
      ),
    ).toBeVisible();
    await user.click(
      within(dialog).getByRole("button", { name: "Disconnect" }),
    );
    expect(
      await screen.findByRole("button", { name: "Connect" }),
    ).toBeVisible();
    const request = sent.find((call) => call.method === "DELETE")!;
    expect(request.headers.get("If-Match")).toBe("7");
    expect(mocks.success).toHaveBeenCalledWith("Storage disconnected.");
  });

  it("will not disconnect while files are only on the storage", async () => {
    current = view(
      connected({ only_there: { files: 12, bytes: 300_000_000 } }),
    );
    mount();
    const button = await screen.findByRole("button", { name: "Disconnect" });
    expect(button).toBeDisabled();
    expect(screen.getByText("12 files are only on this storage.")).toBeVisible();
    expect(button).toHaveAttribute(
      "aria-describedby",
      "library-storage-only-there",
    );
  });

  it("is not shown to a member, who never asks the gateway for it", async () => {
    mocks.role = "member";
    mount();
    expect(
      screen.queryByRole("heading", { name: "Where files are kept" }),
    ).not.toBeInTheDocument();
    await waitFor(() => expect(sent).toEqual([]));
  });
});
