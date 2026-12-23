import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { CopyButton, copyText } from "@/components/ui/copy-button";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("reports failure if the fallback element cannot be created", async () => {
  vi.stubGlobal("navigator", { clipboard: undefined });
  vi.spyOn(document, "createElement").mockImplementationOnce(() => {
    throw new Error("Document unavailable");
  });
  expect(await copyText("fixture-copy-text")).toBe(false);
});

it.each([false, "throw"])(
  "announces failure when both clipboard routes fail (fallback=%s)",
  async (result) => {
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(
      new Error("Copy denied"),
    );
    const fallback = vi.fn(() => {
      if (result === "throw") throw new Error("Fallback denied");
      return false;
    });
    const original = Object.getOwnPropertyDescriptor(document, "execCommand");
    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: fallback,
    });
    try {
      render(<CopyButton value="fixture-copy-text" />);
      await user.click(screen.getByRole("button", { name: "Copy" }));
      expect(fallback).toHaveBeenCalledWith("copy");
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Couldn't copy. Select the text and copy it yourself.",
      );
      expect(screen.queryByText("Copied to clipboard")).toBeNull();
      expect(document.querySelector("textarea.sr-only")).toBeNull();
      const field = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Text to copy" });
      expect(field).toHaveFocus();
      expect(field.value.slice(field.selectionStart, field.selectionEnd)).toBe("fixture-copy-text");
    } finally {
      if (original) Object.defineProperty(document, "execCommand", original);
      else Reflect.deleteProperty(document, "execCommand");
    }
  },
);

it("clears the prior success check and announcement when a repeat copy fails", async () => {
  const user = userEvent.setup();
  vi.spyOn(navigator.clipboard, "writeText")
    .mockResolvedValueOnce()
    .mockRejectedValueOnce(new Error("Repeat denied"));
  const original = Object.getOwnPropertyDescriptor(document, "execCommand");
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: () => false,
  });
  try {
    const { container } = render(<CopyButton value="fixture-copy-text" />);
    const button = screen.getByRole("button", { name: "Copy" });
    const copyIcon = button.querySelector("svg")!.outerHTML;
    await user.click(button);
    expect(screen.getByText("Copied to clipboard")).toBeInTheDocument();
    expect(button.querySelector("svg")!.outerHTML).not.toBe(copyIcon);
    await user.click(button);
    expect(button.querySelector("svg")!.outerHTML).toBe(copyIcon);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't copy. Select the text and copy it yourself.",
    );
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    expect(container).not.toHaveTextContent("Copied to clipboard");
  } finally {
    if (original) Object.defineProperty(document, "execCommand", original);
    else Reflect.deleteProperty(document, "execCommand");
  }
});

it("removes the fallback textarea even when the browser throws", async () => {
  vi.stubGlobal("navigator", { clipboard: undefined });
  const original = Object.getOwnPropertyDescriptor(document, "execCommand");
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: () => {
      throw new Error("Copy is blocked");
    },
  });
  try {
    expect(await copyText("fixture-copy-text")).toBe(false);
    expect(document.querySelector("textarea")).toBeNull();
  } finally {
    document
      .querySelectorAll("textarea")
      .forEach((element) => element.remove());
    if (original) Object.defineProperty(document, "execCommand", original);
    else Reflect.deleteProperty(document, "execCommand");
  }
});

function deniedClipboardFixture() {
  const user = userEvent.setup();
  const write = vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(new Error("Copy denied"));
  const original = Object.getOwnPropertyDescriptor(document, "execCommand");
  Object.defineProperty(document, "execCommand", { configurable: true, value: () => false });
  return {
    user,
    write,
    restore() {
      write.mockRestore();
      if (original) Object.defineProperty(document, "execCommand", original);
      else Reflect.deleteProperty(document, "execCommand");
    },
  };
}

it("focuses and selects the existing fallback after a second failed copy", async () => {
  const { user, restore } = deniedClipboardFixture();
  try {
    render(<CopyButton value="fixture-copy-text" />);
    const button = screen.getByRole("button", { name: "Copy" });
    await user.click(button);
    const field = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "Text to copy" });
    field.setSelectionRange(0, 0);
    button.focus();
    expect(button).toHaveFocus();
    await user.click(button);
    await waitFor(() => expect(field).toHaveFocus());
    expect(field.value.slice(field.selectionStart, field.selectionEnd)).toBe("fixture-copy-text");
  } finally {
    restore();
  }
});

it("removes the manual fallback after a later successful copy", async () => {
  const { user, write, restore } = deniedClipboardFixture();
  try {
    render(<CopyButton value="fixture-copy-text" />);
    const button = screen.getByRole("button", { name: "Copy" });
    await user.click(button);
    expect(await screen.findByRole("textbox", { name: "Text to copy" })).toBeVisible();
    write.mockResolvedValueOnce();
    await user.click(button);
    await waitFor(() => expect(screen.queryByRole("textbox", { name: "Text to copy" })).toBeNull());
    expect(screen.getByText("Copied to clipboard")).toBeInTheDocument();
    expect(button).toHaveFocus();
  } finally {
    restore();
  }
});

it("clears the manual fallback when its value changes", async () => {
  const { user, restore } = deniedClipboardFixture();
  try {
    const { rerender } = render(<CopyButton value="fixture-copy-text" />);
    const button = screen.getByRole("button", { name: "Copy" });
    await user.click(button);
    expect(await screen.findByRole("textbox", { name: "Text to copy" })).toBeVisible();
    button.focus();
    rerender(<CopyButton value="new-fixture-text" />);
    expect(screen.queryByRole("textbox", { name: "Text to copy" })).toBeNull();
    expect(button).toHaveFocus();
  } finally {
    restore();
  }
});

it("does not steal focus on an ordinary rerender with the same copy value", async () => {
  const { user, restore } = deniedClipboardFixture();
  try {
    const { rerender } = render(<CopyButton value="fixture-copy-text" />);
    const button = screen.getByRole("button", { name: "Copy" });
    await user.click(button);
    const field = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "Text to copy" });
    field.setSelectionRange(0, 0);
    button.focus();
    rerender(<CopyButton value="fixture-copy-text" className="fixture-rerender" />);
    expect(field).toBeVisible();
    expect(button).toHaveFocus();
    expect(field.selectionStart).toBe(field.selectionEnd);
  } finally {
    restore();
  }
});
