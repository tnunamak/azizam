import { cleanup, render } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { SubscriptionRow } from "./subscription-row";

afterEach(cleanup);

it("puts the ready state first on the phone's abbreviated subscription line", () => {
  const sub: ComponentProps<typeof SubscriptionRow>["sub"] = {
    kind: "fixture",
    display_name: "Example",
    status: "connected",
    account_email: "sample@example.invalid",
    models: ["sample"],
  };
  const { container } = render(
    <ul><SubscriptionRow sub={sub} now={1_800_000_000_000} onAction={vi.fn()} /></ul>,
  );
  const line = container.querySelector('[data-slot="list-row-meta"]');
  expect(line?.textContent?.trim()).toMatch(/^Ready\s*·.*1 model$/);
});
