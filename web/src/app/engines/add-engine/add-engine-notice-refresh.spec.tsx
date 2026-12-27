import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { focusManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { engineFoldersApi, enginesApi, hostCommandsApi, type EngineDefinition, type EngineDefinitions, type ProcessPreview } from "@/lib/engines-api";
import { definition, definitions } from "../__fixtures__/test-utils";
import { AddEngineDialog } from "./add-engine-dialog";

vi.mock("@/components/shell/session", () => ({
  useViewer: () => ({ authenticated: true, name: "Avery", email: null, role: "owner", admin: true }),
}));

function catalog(): EngineDefinitions {
  const copy = structuredClone(definitions);
  const def: EngineDefinition = {
    ...structuredClone(definition("openai-compatible")),
    definition: "workflow-image-engine",
    title: "Workflow image engine",
    summary: "Makes images from workflows. Azizam starts it from a folder you choose.",
    badge: undefined,
    keywords: [],
    steps: ["Kind", "Address", "What it can do", "Workflows", "Name"],
    capabilities: [{ id: "images", label: "Pictures", kinds: ["image"] }],
    process_slots: {
      folder: { type: "path", kind: "dir", locate: ["main.py"] },
      port: { type: "port", kind: null, locate: [] },
    },
  };
  copy.definitions.push(def);
  return copy;
}

beforeEach(() => {
  vi.spyOn(enginesApi, "definitions").mockResolvedValue(catalog());
  vi.spyOn(enginesApi, "processPreview").mockImplementation(
    async (): Promise<ProcessPreview> => ({ argv: [], cwd: null, port: 8101, problems: [{ code: "missing_slot", slot: "folder", why: "folder: give a value." }] }),
  );
  vi.spyOn(enginesApi, "access").mockResolvedValue({
    plans: [], you: true, not_included: [], category_rules: false, unreadable_plans: 0, sentence: "Only you.", link: "/access",
  });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  focusManager.setFocused(undefined);
});

describe("Add engine setting notices", () => {
  it("re-reads commands and folders when the window regains focus, keeping typed values", async () => {
    const commands = vi.spyOn(hostCommandsApi, "get").mockResolvedValue({ enabled: false, revision: "1" });
    const folders = vi.spyOn(engineFoldersApi, "get").mockResolvedValue({ folders: [], revision: "1" });
    // Mirror the app client's 30s stale window (createQueryClient in @/lib/api),
    // inside which a plain focus refetch would be skipped.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000, gcTime: 0 }, mutations: { retry: false } } });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <AddEngineDialog open onOpenChange={() => undefined} onAdded={() => undefined} onOpenEngine={() => undefined} checkRevealMs={0} />
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole("button", { name: /Workflow image engine/ }));
    const dialog = screen.getByRole("dialog", { name: "Add engine" });
    expect(await within(dialog).findByText(/may not start programs on this computer yet/)).toBeVisible();
    expect(await within(dialog).findByText(/may not start engines from any folder yet/)).toBeVisible();
    await user.type(within(dialog).getByLabelText(/^Folder/), "/srv/engines/studio");

    // The owner allows both in the Settings tab, then comes back.
    commands.mockResolvedValue({ enabled: true, revision: "2" });
    folders.mockResolvedValue({ folders: ["/srv/engines"], revision: "2" });
    act(() => focusManager.setFocused(false));
    await act(async () => focusManager.setFocused(true));

    await waitFor(() => expect(within(dialog).queryByText(/may not start programs on this computer yet/)).toBeNull());
    await waitFor(() => expect(within(dialog).queryByText(/may not start engines from any folder yet/)).toBeNull());
    expect(within(dialog).getByLabelText(/^Folder/)).toHaveValue("/srv/engines/studio");
  });

  it("keeps the last known notice when the re-read on focus fails", async () => {
    const commands = vi.spyOn(hostCommandsApi, "get").mockResolvedValue({ enabled: false, revision: "1" });
    vi.spyOn(engineFoldersApi, "get").mockResolvedValue({ folders: ["/srv/engines"], revision: "1" });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000, gcTime: 0 }, mutations: { retry: false } } });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <AddEngineDialog open onOpenChange={() => undefined} onAdded={() => undefined} onOpenEngine={() => undefined} checkRevealMs={0} />
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole("button", { name: /Workflow image engine/ }));
    const dialog = screen.getByRole("dialog", { name: "Add engine" });
    expect(await within(dialog).findByText(/may not start programs on this computer yet/)).toBeVisible();
    commands.mockRejectedValue(new Error("unreachable"));
    act(() => focusManager.setFocused(false));
    await act(async () => focusManager.setFocused(true));
    await waitFor(() => expect(commands).toHaveBeenCalledTimes(2));
    expect(within(dialog).getByText(/may not start programs on this computer yet/)).toBeVisible();
  });
});
