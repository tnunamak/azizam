// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { networkFetch } from "@/lib/network-error";
import { LibraryPicker } from "./library-picker";

// All reads are invented empty/display-only pages. No service, account,
// selection, file chooser, media link or download is used by these tests.
vi.mock("@/lib/network-error", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/network-error")>(),
  networkFetch: vi.fn(),
}));
const read = vi.mocked(networkFetch);

afterEach(() => {
  cleanup();
  read.mockReset();
  vi.useRealTimers();
});

function page(assets: unknown[], next_cursor: string | null) {
  return { ok: true, json: async () => ({ assets, next_cursor }) } as Response;
}

const picture = { asset_id: "fixture-picture", kind: "image", media_type: "image/png", title: "Invented picture" };

function openPicker() {
  return render(
    <LibraryPicker open kind="image" noun="picture" onOpenChange={vi.fn()} onPick={vi.fn()} />,
  );
}

describe("partially loaded Library words", () => {
  it("does not call an empty page the whole empty Library when more pages exist", async () => {
    read.mockResolvedValueOnce(page([], "fixture-next"));
    openPicker();
    expect(await screen.findByText("No compatible pictures loaded yet")).toBeTruthy();
    expect(screen.queryByText("No pictures in your Library yet")).toBeNull();
    expect(screen.getByRole("button", { name: "Show more" })).toBeTruthy();
    expect(screen.getByText("Show more to check more of your Library.")).toBeTruthy();
    expect(screen.getByRole("status").textContent).toBe(
      "No compatible pictures loaded yet. Show more to check more of your Library.",
    );
  });

  it("describes search as loaded-only until the last page is here", async () => {
    read.mockResolvedValueOnce(page([picture], "fixture-next"));
    read.mockResolvedValueOnce(page([], null));
    openPicker();
    expect(await screen.findByRole("searchbox", { name: "Search loaded pictures" })).toBeTruthy();
    expect(screen.queryByRole("searchbox", { name: "Search your pictures" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    expect(await screen.findByRole("searchbox", { name: "Search your pictures" })).toBeTruthy();
  });

  it("updates local day headings at midnight without another Library read", async () => {
    vi.useFakeTimers();
    const before = new Date(2026, 0, 2, 23, 59, 59);
    vi.setSystemTime(before);
    read.mockResolvedValue(page([{ ...picture, created_at: before.toISOString() }], null));
    await act(async () => { openPicker(); });
    expect(screen.getByText("Today")).toBeTruthy();
    const initialReads = read.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(screen.getByText("Yesterday")).toBeTruthy();
    expect(screen.queryByText("Today")).toBeNull();
    expect(read).toHaveBeenCalledTimes(initialReads);
  });
});
