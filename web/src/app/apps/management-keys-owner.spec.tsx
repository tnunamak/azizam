import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ManagementKeysOwnerSection } from "./management-keys-owner";
import { adminFetch } from "@/lib/api";
import { peopleApi } from "@/app/people/people-api";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  adminFetch: vi.fn(),
}));
vi.mock("@/lib/toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/toast")>()),
  toast: { success: vi.fn(), error: vi.fn() },
}));

const NOW = Math.floor(Date.now() / 1000);
const base = {
  subject_kind: "user",
  app_id: null,
  prefix: "opk_x",
  created_at: NOW - 600,
  expires_at: NOW + 86400,
  revoked_at: null,
  last_used_at: null,
};
const credentials = [
  { ...base, id: "mk-1", subject_id: "ada", display_name: "Build agent", scopes: ["manage"] },
  { ...base, id: "mk-2", subject_id: "bo", display_name: "Watcher", scopes: ["read"], revoked_at: NOW },
  { ...base, id: "mk-3", subject_id: "ada", display_name: "Setup agent", scopes: ["apps"] },
  // Not management keys: an App key and a service key stay out of this list.
  { ...base, id: "app-1", subject_kind: "app", subject_id: "app", display_name: "Laptop", scopes: [] },
  { ...base, id: "svc-1", subject_kind: "service_account", subject_id: "svc", display_name: "Admin key", scopes: [] },
];

beforeEach(() => {
  vi.spyOn(peopleApi, "people").mockResolvedValue({
    people: [
      { id: "ada", name: "Ada", email: null },
      { id: "bo", name: "Bo", email: null },
    ],
    access_plans: [],
  } as never);
  vi.mocked(adminFetch).mockReset();
  vi.mocked(adminFetch).mockImplementation(async (path: string, init?: { method?: string }) => {
    if (init?.method === "DELETE") return { credential: {} } as never;
    return { credentials } as never;
  });
});
afterEach(() => cleanup());

function renderSection() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ManagementKeysOwnerSection />
    </QueryClientProvider>,
  );
}

it("lists everyone's management keys by person, leaves other keys out, and revokes one after asking", async () => {
  const user = userEvent.setup();
  renderSection();
  expect(await screen.findByText("Build agent · Ada")).toBeVisible();
  expect(screen.getByText("Watcher · Bo")).toBeVisible();
  const setup = screen.getByText("Setup agent · Ada").closest("[data-slot=setting-row]");
  expect(setup).toHaveTextContent("Set up new apps");
  expect(screen.queryByText(/Laptop/)).toBeNull();
  expect(screen.queryByText(/Admin key/)).toBeNull();
  // An ended key has no Revoke button.
  expect(screen.queryByRole("button", { name: "Revoke Watcher" })).toBeNull();
  expect(screen.getByText("Revoked")).toBeVisible();

  await user.click(screen.getByRole("button", { name: "Revoke Build agent" }));
  const confirm = await screen.findByRole("dialog");
  expect(confirm).toHaveTextContent("It acts as Ada.");
  await user.click(within(confirm).getByRole("button", { name: "Revoke key" }));
  await waitFor(() =>
    expect(adminFetch).toHaveBeenCalledWith("/admin/api/credentials/mk-1", { method: "DELETE" }),
  );
});
