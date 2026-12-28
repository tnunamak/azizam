import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { Button } from "./button";
import { CardTitle } from "./card";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "./dialog";
import { Sheet, SheetContent, SheetDescription, SheetTitle } from "./sheet";
import { Popover, PopoverContent, PopoverTrigger } from "./popover";
import { CodeBlock } from "../product/code-block";

afterEach(cleanup);

it("caps overlay sizing and scrolls tall content", () => {
  const dialog = render(<Dialog defaultOpen><DialogContent><DialogTitle>Choose</DialogTitle><DialogDescription>One option</DialogDescription></DialogContent></Dialog>);
  expect(screen.getByRole("dialog")).toHaveClass("max-h-[calc(100dvh-2rem)]", "overflow-y-auto");
  dialog.unmount();
  const sheet = render(<Sheet defaultOpen><SheetContent><SheetTitle>Choose</SheetTitle><SheetDescription>One option</SheetDescription></SheetContent></Sheet>);
  expect(screen.getByRole("dialog")).toHaveClass("max-h-dvh", "overflow-y-auto");
  sheet.unmount();
  render(<Popover defaultOpen><PopoverTrigger>Filters</PopoverTrigger><PopoverContent>Options</PopoverContent></Popover>);
  expect(screen.getByText("Options")).toHaveClass("max-w-[calc(100vw-2rem)]");
});

it("visually dims aria-disabled buttons and makes code scroll stops visible", () => {
  render(<><Button aria-disabled>Refresh</Button><CodeBlock code="const note = 1;" /></>);
  expect(screen.getByRole("button", { name: "Refresh" })).toHaveClass("aria-disabled:opacity-50");
  expect(screen.getByRole("tabpanel")).toHaveClass("focus-visible:ring-[3px]");
  const code = screen.getByText("const note = 1;").closest("pre");
  expect(code).toHaveAttribute("tabindex", "0");
  expect(code).toHaveAttribute("aria-label", "Text code");
});

it("exposes card titles in heading navigation", () => {
  render(<><CardTitle>Summary</CardTitle><CardTitle level={3}>Detail</CardTitle></>);
  expect(screen.getByRole("heading", { level: 2, name: "Summary" })).toBeInTheDocument();
  expect(screen.getByRole("heading", { level: 3, name: "Detail" })).toBeInTheDocument();
});
