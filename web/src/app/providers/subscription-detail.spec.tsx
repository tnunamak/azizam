import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { adminFetch } from "@/lib/api";
import { SubscriptionsSection } from "./subscriptions-section";
vi.mock("@/lib/api", async (original) => ({ ...await original<typeof import("@/lib/api")>(), adminFetch: vi.fn() }));
afterEach(() => { cleanup(); window.history.replaceState({}, "", "/providers/"); vi.clearAllMocks(); });
function show(enabled = true) {
  vi.mocked(adminFetch).mockResolvedValue({ subscriptions: [
    { kind: "fixture", display_name: "Fixture", status: "disconnected" },
  ] });
  render(<QueryClientProvider client={new QueryClient()}><SubscriptionsSection enabled={enabled} /></QueryClientProvider>);
}
it("opens a saved detail link for a disconnected plan and returns to the list", async () => {
  window.history.replaceState({}, "", "/providers/?subscription=fixture");
  show();
  expect(await screen.findByRole("heading", { name: "Fixture subscription" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("link", { name: "Back to Providers" }));
  expect(window.location.search).toBe("");
  expect(await screen.findByRole("link", { name: "View Fixture subscription" })).toHaveAttribute("href", "/providers/?subscription=fixture");
});
it("shows an unknown link rather than selecting the first plan", async () => {
  window.history.replaceState({}, "", "/providers/?subscription=missing");
  show();
  expect(await screen.findByText("Plan not found")).toBeInTheDocument();
});
it("does not fetch connection data for a non-owner", () => { show(false); expect(adminFetch).not.toHaveBeenCalled(); });
it("shows no usage for a plan that is not connected, and offers to connect it", async () => {
  window.history.replaceState({}, "", "/providers/?subscription=fixture");
  show();
  expect(await screen.findByRole("button", { name: "Connect" })).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Plan limits" })).toBeNull();
  expect(screen.queryByRole("group", { name: "Used through Azizam" })).toBeNull();
});

it("ages the displayed allowance after reset without a reload", async () => {
  vi.useFakeTimers();
  const now = Date.now();
  const { SubscriptionDetails } = await import("./subscriptions-section");
  const { act } = await import("@testing-library/react");
  render(<SubscriptionDetails sub={{ kind: "fixture", status: "connected", usage_limits: {
    captured_at: now / 1000, windows: [{ id: "account", scope: "Account", source: "runner", used_percent: 42,
      window_minutes: 300, resets_at: now / 1000 + 1 }] } }} subscriptions={[]} />);
  expect(screen.getByText(/42% used/)).toBeInTheDocument();
  act(() => { vi.advanceTimersByTime(30_001); });
  expect(screen.getByText(/out of date/i)).toBeInTheDocument();
  expect(screen.queryByText(/42% used/)).not.toBeInTheDocument();
  vi.useRealTimers();
});

it.each([5, 6])("shows a truthful disclosure for %s models", async (count) => {
  const { SubscriptionDetails } = await import("./subscriptions-section");
  const models = Array.from({ length: count }, (_, index) => `model-${index + 1}`);
  render(<SubscriptionDetails sub={{ kind: "fixture", status: "connected", models }} subscriptions={[]} showRouteEditor />);
  expect(screen.getByText("model-5")).toBeVisible();
  if (count === 5) {
    expect(screen.queryByRole("button", { name: /Show all .* models/ })).toBeNull();
    return;
  }
  const disclosure = screen.getByRole("button", { name: "Show all 6 models" });
  expect(disclosure).toHaveAttribute("aria-expanded", "false");
  expect(document.getElementById(disclosure.getAttribute("aria-controls")!)).not.toBeNull();
  expect(screen.getByText("model-6")).not.toBeVisible();
  disclosure.focus();
  fireEvent.click(disclosure);
  expect(screen.getByText("model-6")).toBeVisible();
  expect(disclosure).toHaveAttribute("aria-expanded", "true");
  expect(disclosure).toHaveFocus();
  expect(disclosure).toHaveTextContent("Show fewer");
  fireEvent.click(disclosure);
  expect(screen.getByText("model-6")).not.toBeVisible();
  expect(disclosure).toHaveFocus();
});

it("keeps a model with a reasoning-level warning visible beyond the first five", async () => {
  const { SubscriptionDetails } = await import("./subscriptions-section");
  const models = Array.from({ length: 7 }, (_, index) => `model-${index + 1}`);
  render(<SubscriptionDetails sub={{
    kind: "fixture", status: "connected", models, top_effort: "low",
    model_details: [{ slug: "model-7", efforts: ["high"] }],
  }} subscriptions={[]} showRouteEditor />);
  expect(screen.getByText("model-7")).toBeVisible();
  expect(screen.getByText(/this model has no level at or below low/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Show all 7 models" })).toHaveAttribute("aria-expanded", "false");
});

it("puts models beyond the first five behind the button when every model has a route, as real plans do", async () => {
  const { SubscriptionDetails } = await import("./subscriptions-section");
  const models = Array.from({ length: 7 }, (_, index) => `model-${index + 1}`);
  render(<SubscriptionDetails sub={{
    kind: "fixture", status: "connected", models,
    routes: models.map((id) => ({ id: `fixture/${id}`, logical_model: id, service_id: "fixture", model_id: id })),
  }} subscriptions={[]} showRouteEditor />);
  const routeButton = screen.getByRole("button", { name: "Route order for model-5" });
  expect(routeButton).toBeVisible();
  expect(routeButton).toHaveTextContent(/^Route order$/);
  const row = within(routeButton.closest("li")!);
  expect(row.getByText("model-5")).toBeVisible();
  expect(row.getByText("fixture/model-5")).toBeVisible();
  expect(row.getByRole("button", { name: "Copy the pinned name for model-5" })).toBeVisible();
  expect(row.queryByRole("textbox")).toBeNull();
  expect(screen.queryByRole("button", { name: "Route order for model-7" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Show all 7 models" }));
  expect(screen.getByRole("button", { name: "Route order for model-7" })).toBeVisible();
});
