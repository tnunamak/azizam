import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { DiscoveryTabs } from "@/components/product/discovery-tabs";

describe("DiscoveryTabs", () => {
  it("renders named discovery links and marks only Models as current", () => {
    render(<DiscoveryTabs current="models" />);
    const navigation = screen.getByRole("navigation", { name: "Discovery" });
    expect(navigation).toBeInTheDocument();
    const models = within(navigation).getByRole("link", { name: "Models" });
    const workflows = within(navigation).getByRole("link", { name: "Workflows" });
    expect(models).toHaveAttribute("href", "/models");
    expect(workflows).toHaveAttribute("href", "/workflows");
    expect(models).toHaveAttribute("aria-current", "page");
    expect(workflows).not.toHaveAttribute("aria-current");
  });

  it("marks only Workflows as the current page when workflows is current", () => {
    render(<DiscoveryTabs current="workflows" />);
    expect(screen.getByRole("link", { name: "Workflows" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "Models" })).not.toHaveAttribute("aria-current");
  });
});
