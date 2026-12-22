import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { adminFetch } from "@/lib/api";
import { SignedNamesDialog } from "./signed-names";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  adminFetch: vi.fn(),
}));

const programs = [{ id: "open_webui", label: "Open WebUI", needs: "Open WebUI 0.9.6 or later" }];
const path = "/admin/api/apps/chat/signed-names";
const onClose = vi.fn();
const onChanged = vi.fn();

function open(program: string | null) {
  vi.mocked(adminFetch).mockImplementation(async (_path: string, init?: { method?: string }) => ({
    signed_names: {
      program: init?.method === "PUT" ? "open_webui" : init?.method === "DELETE" ? null : program,
      programs,
      ...(init?.method === "PUT" ? { settings: { SEND_NAMES: "true", NAME_SECRET: "s3cret" } } : {}),
    },
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <SignedNamesDialog app={{ id: "chat" }} appName="Family chat" onClose={onClose} onChanged={onChanged} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(adminFetch).mockReset();
  onClose.mockReset();
  onChanged.mockReset();
});
afterEach(cleanup);

it("says what turning it on does, then shows the settings to copy once", async () => {
  open(null);
  expect(await screen.findByText("Needs Open WebUI 0.9.6 or later.")).toBeVisible();
  expect(screen.getByRole("dialog")).toHaveAccessibleDescription(/they can share or delete it/);
  fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
  expect(await screen.findByRole("textbox", { name: "NAME_SECRET" })).toHaveValue("s3cret");
  expect(screen.getByRole("textbox", { name: "SEND_NAMES" })).toHaveValue("true");
  expect(adminFetch).toHaveBeenLastCalledWith(path, { method: "PUT", body: { program: "open_webui" } });
  expect(onChanged).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  expect(onClose).toHaveBeenCalledOnce();
});

it("turns it off, or makes a new secret, when it is on", async () => {
  open("open_webui");
  expect(await screen.findByText("A new secret stops the one it uses now.")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Turn on" })).toBeNull();
  expect(screen.getByRole("button", { name: "Make a new secret" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Turn off" }));
  await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
  expect(adminFetch).toHaveBeenLastCalledWith(path, { method: "DELETE" });
});

it("keeps the dialog open and says why when the change is refused", async () => {
  open(null);
  await screen.findByText("Needs Open WebUI 0.9.6 or later.");
  vi.mocked(adminFetch).mockRejectedValueOnce(new Error("Only the owner can let an app name people."));
  fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Only the owner can let an app name people.");
  expect(onClose).not.toHaveBeenCalled();
});
