import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";

import {
  WorkflowInputs,
  parseWorkflowInputs,
  readWorkflowInputValue,
  setWorkflowInputValue,
  workflowDefaults,
  type WorkflowInputMapping,
  type WorkflowInput,
} from "@/app/try/workflow-inputs";

const inputs: WorkflowInput[] = [
  {
    name: "prompt",
    type: "string",
    request_field: "text",
    required: true,
    default: "stone arch",
  },
  {
    name: "steps",
    type: "integer",
    description: "Sampling steps.",
    minimum: 1,
    maximum: 50,
    default: 8,
  },
  {
    name: "guidance",
    type: "number",
    minimum: 0,
    maximum: 10,
  },
  {
    name: "transparent_background",
    type: "boolean",
    default: false,
  },
  {
    name: "size",
    type: "string",
    enum: ["512x512", "1024x1024"],
    default: "1024x1024",
  },
  {
    name: "source_image",
    type: "asset",
    required: true,
  },
  {
    name: "seed",
    type: "integer",
    ignored: true,
    default: 0,
  },
];

const mapping: WorkflowInputMapping = {
  prompt: { in: "body", field: "prompt" },
  width: { in: "body", field: "size", combine: ["width", "height"] },
  height: { in: "body", field: "size", combine: ["width", "height"] },
  steps: { in: "extension", field: "steps" },
};

const mappedInputs: WorkflowInput[] = [
  { name: "prompt", type: "string", required: true },
  { name: "width", type: "integer", default: 1024, request_field: "size" },
  { name: "height", type: "integer", default: 768, request_field: "size" },
  {
    name: "steps",
    type: "integer",
    default: 8,
    applies: "Workflow extension",
  },
];

const assetBodyInputs: WorkflowInput[] = [
  {
    name: "reference_image",
    type: "asset",
    required: true,
    applies: "Request body",
  },
];

const rawSizeInputs: WorkflowInput[] = [
  { name: "size", type: "string", request_field: "size", default: "1280x720" },
  { name: "width", type: "integer", default: 1024, request_field: "size" },
  { name: "height", type: "integer", default: 768, request_field: "size" },
];

const unsupportedCombineInputs: WorkflowInput[] = [
  { name: "left", type: "integer", default: 1, request_field: "crop" },
  { name: "top", type: "integer", default: 2, request_field: "crop" },
];

afterEach(cleanup);

describe("workflow input helpers", () => {
  it("drops mapped upload examples from the form and extension", () => {
    const upload: WorkflowInput[] = [{ name: "picture", type: "string", asset: true }];
    const mapping: WorkflowInputMapping = {
      picture: { in: "file+extension", field: "image" },
    };
    const example = {
      model: "edit",
      image: "example.png",
      extensions: '{"other":{"keep":true},"com.azizam.workflow":{"image":"example.png"}}',
    };
    const defaults = workflowDefaults(upload, example, mapping);
    expect(defaults).not.toHaveProperty("image");
    expect(JSON.parse(defaults.extensions as string)).toEqual({
      other: { keep: true },
      "com.azizam.workflow": {},
    });
    expect(defaults.model).toBe("edit");
    expect(example.image).toBe("example.png");
  });

  it("clears editable examples before applying defaults inside request envelopes", () => {
    const inputs: WorkflowInput[] = [
      { name: "seed", type: "integer", default: 42 },
      { name: "mode", type: "string", enum: ["fast", "best"] },
      { name: "format", type: "string", enum: ["png"] },
      { name: "steps", type: "integer", default: 8 },
    ];
    expect(workflowDefaults(inputs, {
      request: {
        model: "fixed-model",
        seed: 0,
        mode: "fast",
        format: "png",
        extensions: { "com.azizam.workflow": { steps: 1 }, other: { keep: true } },
      },
    }, { steps: { in: "extension", field: "steps" } })).toEqual({
      request: {
        model: "fixed-model",
        seed: 42,
        format: "png",
        extensions: { "com.azizam.workflow": { steps: 8 }, other: { keep: true } },
      },
    });
  });

  it("uses declared defaults while preserving extra protocol fields", () => {
    expect(
      workflowDefaults(inputs, {
        text: "kept prompt",
        guidance: 3.5,
        extra_passthrough: "kept",
      }),
    ).toEqual({
      text: "stone arch",
      steps: 8,
      transparent_background: false,
      size: "1024x1024",
      extra_passthrough: "kept",
    });
  });

  it("drops example values the manifest does not declare as a default", () => {
    // guidance has no default: 3.5 was the catalog's illustration, not a choice.
    expect(
      workflowDefaults(inputs, { guidance: 3.5, extra_passthrough: "kept" }),
    ).not.toHaveProperty("guidance");
  });

  it("replaces example combined size with declared defaults", () => {
    expect(workflowDefaults(mappedInputs, { size: "640x480" })).toEqual({
      size: "1024x768",
      extensions: { "com.azizam.workflow": { steps: 8 } },
    });
  });

  it("deep clones nested example data before adding defaults", () => {
    const example = {
      request: {
        model: "slow",
        extensions: { "com.azizam.workflow": { steps: 4 } },
      },
    };

    const defaults = workflowDefaults(mappedInputs, example, mapping);
    setWorkflowInputValue(defaults, mappedInputs, mappedInputs[3], 10, mapping);

    expect(defaults.request).toEqual({
      model: "slow",
      size: "1024x768",
      extensions: { "com.azizam.workflow": { steps: 10 } },
    });
    expect(example.request.extensions["com.azizam.workflow"].steps).toBe(4);
  });

  it("parses and validates typed values", () => {
    expect(
      parseWorkflowInputs(
        JSON.stringify({
          text: "stone arch",
          steps: 12,
          guidance: 3.5,
          transparent_background: true,
          size: "512x512",
          extra_passthrough: "kept",
        }),
        inputs,
      ),
    ).toMatchObject({
      text: "stone arch",
      steps: 12,
      guidance: 3.5,
      transparent_background: true,
      size: "512x512",
      extra_passthrough: "kept",
    });
  });

  it("throws useful validation errors", () => {
    expect(() =>
      parseWorkflowInputs(JSON.stringify({ steps: 12 }), inputs),
    ).toThrow("Prompt is required.");
    expect(() =>
      parseWorkflowInputs(JSON.stringify({ text: "x", steps: 12.5 }), inputs),
    ).toThrow("Steps must be a whole number.");
    expect(() =>
      parseWorkflowInputs(JSON.stringify({ text: "x", guidance: 11 }), inputs),
    ).toThrow("Guidance must be at most 10.");
    expect(() =>
      parseWorkflowInputs(
        JSON.stringify({ text: "x", size: "128x128" }),
        inputs,
      ),
    ).toThrow("Size must be one of: 512x512, 1024x1024.");
  });

  it("writes real route mappings including size and workflow extensions", () => {
    const body = workflowDefaults(
      mappedInputs,
      { model: "extension" },
      mapping,
    );
    expect(body).toEqual({
      model: "extension",
      size: "1024x768",
      extensions: { "com.azizam.workflow": { steps: 8 } },
    });

    setWorkflowInputValue(body, mappedInputs, mappedInputs[1], 512, mapping);
    setWorkflowInputValue(body, mappedInputs, mappedInputs[3], 12, mapping);

    expect(body.size).toBe("512x768");
    expect(body.extensions).toEqual({
      "com.azizam.workflow": { steps: 12 },
    });
    expect(
      readWorkflowInputValue(body, mappedInputs, mappedInputs[1], mapping),
    ).toBe(512);
  });

  it("combines shared request_field size without explicit mapping", () => {
    const body = workflowDefaults(mappedInputs);
    expect(body.size).toBe("1024x768");

    setWorkflowInputValue(body, mappedInputs, mappedInputs[1], 640);
    expect(body.size).toBe("640x768");
  });

  it("leaves unsupported shared request fields to Advanced JSON", () => {
    const body = workflowDefaults(unsupportedCombineInputs);

    expect(body).toEqual({});
    setWorkflowInputValue(
      body,
      unsupportedCombineInputs,
      unsupportedCombineInputs[0],
      3,
    );
    expect(body).toEqual({});
  });

  it("keeps extension form fields as JSON strings for multipart requests", () => {
    const form = {
      prompt: "edit this",
      size: "1024x768",
      extensions:
        '{"com.example.other":{"kept":true},"com.azizam.workflow":{"steps":8}}',
    };

    setWorkflowInputValue(form, mappedInputs, mappedInputs[3], 10, mapping);

    expect(form.extensions).toBe(
      '{"com.example.other":{"kept":true},"com.azizam.workflow":{"steps":10}}',
    );
  });

  it("rejects invalid extension JSON instead of overwriting it", () => {
    expect(() =>
      parseWorkflowInputs(
        JSON.stringify({ extensions: '{"com.azizam.workflow":' }),
        mappedInputs,
        mapping,
      ),
    ).toThrow("extensions must be valid JSON before using guided controls.");
  });

  it("removes numeric fields when users clear them", () => {
    const body = { steps: 8 };
    setWorkflowInputValue(body, inputs, inputs[1], undefined);
    expect(body).toEqual({});
  });

  it("validates and edits required asset strings in JSON requests", () => {
    expect(() => parseWorkflowInputs("{}", assetBodyInputs)).toThrow(
      "Reference image is required.",
    );

    const body = {};
    setWorkflowInputValue(
      body,
      assetBodyInputs,
      assetBodyInputs[0],
      "https://example.test/reference.png",
    );

    expect(body).toEqual({
      reference_image: "https://example.test/reference.png",
    });
    expect(() =>
      parseWorkflowInputs(JSON.stringify(body), assetBodyInputs),
    ).not.toThrow();
  });

  it("lets literal size edit the raw size field beside width and height", () => {
    const body = workflowDefaults(rawSizeInputs);

    expect(body).toEqual({ size: "1280x720" });
    expect(readWorkflowInputValue(body, rawSizeInputs, rawSizeInputs[0])).toBe(
      "1280x720",
    );

    setWorkflowInputValue(body, rawSizeInputs, rawSizeInputs[0], "640x480");
    expect(body.size).toBe("640x480");

    setWorkflowInputValue(body, rawSizeInputs, rawSizeInputs[1], 320);
    expect(body.size).toBe("320x480");
  });
});

describe("WorkflowInputs", () => {
  it("keeps short-string Enter submission and long-string multiline editing", async () => {
    const submitted = vi.fn();
    function Form() {
      const [json, setJson] = useState(JSON.stringify({ prompt: "short" }));
      return (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            submitted();
          }}
        >
          <WorkflowInputs
            inputs={[{ name: "prompt", type: "string" }]}
            json={json}
            onChange={setJson}
          />
          <button type="submit">Run</button>
        </form>
      );
    }
    const user = userEvent.setup();
    render(<Form />);
    const prompt = screen.getByRole("textbox", { name: "Prompt" });
    await user.click(prompt);
    await user.keyboard("{Enter}");
    expect(submitted).toHaveBeenCalledTimes(1);
    expect(prompt).toHaveValue("short");
    fireEvent.keyDown(prompt, { key: "Enter", isComposing: true });
    expect(submitted).toHaveBeenCalledTimes(1);
    await user.clear(prompt);
    await user.paste("x".repeat(81));
    await user.keyboard("{Enter}");
    expect(prompt).toHaveValue("x".repeat(81) + "\n");
    expect(submitted).toHaveBeenCalledTimes(1);
    // A short pasted multi-line prompt keeps its newline, grows instead of
    // hiding the second line, and Enter adds a line rather than submitting.
    await user.clear(prompt);
    await user.paste("a cat\non a mat");
    expect(prompt).toHaveValue("a cat\non a mat");
    expect(prompt.className).not.toContain("h-11");
    await user.keyboard("{Enter}");
    expect(submitted).toHaveBeenCalledTimes(1);
    await user.clear(prompt);
    screen.getByRole("button", { name: "Run" }).setAttribute("disabled", "");
    await user.keyboard("{Enter}");
    expect(submitted).toHaveBeenCalledTimes(1);
  });

  it("preserves the focused string control and caret across 80 characters", async () => {
    function ControlledInputs() {
      const [json, setJson] = useState(
        JSON.stringify({ prompt: "x".repeat(79) }),
      );
      return (
        <WorkflowInputs
          inputs={[{ name: "prompt", type: "string" }]}
          json={json}
          onChange={setJson}
        />
      );
    }
    const user = userEvent.setup();
    render(<ControlledInputs />);
    const prompt = screen.getByRole("textbox", { name: "Prompt" });
    await user.click(prompt);
    await user.keyboard("ab");
    expect(screen.getByRole("textbox", { name: "Prompt" })).toBe(prompt);
    expect(prompt).toHaveFocus();
    expect(prompt).toHaveValue("x".repeat(79) + "ab");
    expect((prompt as HTMLTextAreaElement).selectionStart).toBe(81);
    await user.keyboard("{Backspace}{Backspace}");
    expect(screen.getByRole("textbox", { name: "Prompt" })).toBe(prompt);
    expect(prompt).toHaveFocus();
    expect((prompt as HTMLTextAreaElement).selectionStart).toBe(79);
    await user.paste("long pasted text");
    expect(screen.getByRole("textbox", { name: "Prompt" })).toBe(prompt);
    expect(prompt).toHaveFocus();
    expect(prompt).toHaveValue("x".repeat(79) + "long pasted text");
    expect((prompt as HTMLTextAreaElement).selectionStart).toBe(95);
  });

  it("updates the exact native request field and preserves advanced JSON", () => {
    const onChange = vi.fn();
    render(
      <WorkflowInputs
        inputs={inputs}
        json={JSON.stringify(
          { text: "old", extra_passthrough: "kept" },
          null,
          2,
        )}
        onChange={onChange}
      />,
    );

    const prompt = screen.getByRole("textbox", { name: /Prompt Required/ });
    fireEvent.change(prompt, { target: { value: "new" } });

    const last = JSON.parse(onChange.mock.calls.at(-1)?.[0] ?? "{}");
    expect(last).toMatchObject({
      text: "new",
      extra_passthrough: "kept",
    });
    expect(last.prompt).toBeUndefined();
  });

  it("renders typed controls and explains file and ignored inputs", () => {
    render(
      <WorkflowInputs
        inputs={inputs}
        json={JSON.stringify(workflowDefaults(inputs), null, 2)}
        onChange={() => undefined}
        onFileChange={() => undefined}
        technical
      />,
    );

    // Optional inputs wait under "More options".
    fireEvent.click(screen.getByText("More options"));
    expect(screen.getByRole("spinbutton", { name: "Steps" })).toHaveAttribute(
      "max",
      "50",
    );
    expect(screen.getByText("Sampling steps.")).toBeVisible();
    expect(
      screen.getByRole("checkbox", { name: "Transparent background" }),
    ).toBeInTheDocument();
    // A file input gets the picture picker itself, not a text box.
    const picture = screen.getByRole("group", { name: /Source image/ });
    expect(
      within(picture).getByRole("button", { name: "Choose a file" }),
    ).toBeVisible();
    expect(screen.queryByRole("textbox", { name: /Source image/ })).toBeNull();
    // The owner's detail is in a folded disclosure under the picture, not in its helper text.
    const detail = within(picture).getByText("API details").closest("details");
    expect(detail).not.toHaveAttribute("open");
    expect(detail).toHaveTextContent(/Sent as the file part source_image\./);
    expect(screen.queryByText("Input details")).toBeNull();
    // An ignored input is not a control, so it has no row, and nothing lists it apart.
    expect(screen.queryByRole("textbox", { name: "Seed" })).toBeNull();
    expect(screen.queryByRole("spinbutton", { name: "Seed" })).toBeNull();
    expect(screen.queryByText(/Known input, but this route ignores it/)).toBeNull();
  });

  describe("each input's detail is its own helper text", () => {
    // A change-strength input as a manifest sends it: a label, a plain help line, and a request field the
    // workflow extension carries. Before it had a help line, its only description was in a separate list.
    const changeStrength: WorkflowInput = {
      name: "strength",
      type: "number",
      label: "change strength",
      help: "Keep at 1 to change the whole picture.",
      minimum: 0,
      maximum: 1,
      applies: "Workflow extension",
      request_field: "strength",
    };
    function Form({ owner }: { owner: boolean }) {
      const [json, setJson] = useState("{}");
      return (
        <WorkflowInputs inputs={[changeStrength]} json={json} onChange={setJson} technical={owner} />
      );
    }

    it("shows the manifest's help under the input's own control, for a member", () => {
      render(<Form owner={false} />);
      const control = screen.getByRole("spinbutton", { name: "Change strength" });
      expect(control.closest("label")).toHaveTextContent(
        "Keep at 1 to change the whole picture.",
      );
      expect(screen.queryByText(/Writes strength/)).toBeNull();
      expect(screen.queryByText("Input details")).toBeNull();
    });

    it("gives the owner the technical detail in a folded disclosure, never in the helper text", () => {
      render(<Form owner />);
      const control = screen.getByRole("spinbutton", { name: "Change strength" });
      expect(control.closest("label")).toHaveTextContent("Keep at 1 to change the whole picture.");
      expect(control.closest("label")).not.toHaveTextContent(/Writes strength/);
      const disclosure = screen.getByText("API details").closest("details");
      expect(disclosure).not.toBeNull();
      expect(disclosure).not.toHaveAttribute("open");
      expect(disclosure).toHaveTextContent("Writes strength · range 0 to 1. Workflow extension.");
      expect(screen.queryByText("Input details")).toBeNull();
    });
  });

  describe("a control's accessible description is its helper text, then its problem", () => {
    const strength: WorkflowInput = {
      name: "strength",
      type: "number",
      help: "Keep at 1 to change the whole picture.",
      required: true,
      minimum: 0,
      maximum: 1,
    };
    const picture: WorkflowInput = {
      name: "source_image",
      type: "asset",
      required: true,
      help: "The picture to change.",
    };

    it("describes a number control by its helper text", () => {
      render(<WorkflowInputs inputs={[strength]} json="{}" onChange={() => undefined} />);
      expect(screen.getByRole("spinbutton", { name: /Strength/ })).toHaveAccessibleDescription(
        "Keep at 1 to change the whole picture.",
      );
    });

    it("describes a control with a problem by its helper text and then the problem", () => {
      render(
        <WorkflowInputs
          inputs={[strength]}
          json="{}"
          onChange={() => undefined}
          problems={{ strength: "Enter a number from 0 to 1." }}
        />,
      );
      expect(screen.getByRole("spinbutton", { name: /Strength/ })).toHaveAccessibleDescription(
        "Keep at 1 to change the whole picture. Enter a number from 0 to 1.",
      );
    });

    it("describes a picture's Choose a file button by its helper text", () => {
      render(
        <WorkflowInputs
          inputs={[picture]}
          json="{}"
          onChange={() => undefined}
          onFileChange={() => undefined}
        />,
      );
      const group = screen.getByRole("group", { name: /Source image/ });
      expect(
        within(group).getByRole("button", { name: "Choose a file" }),
      ).toHaveAccessibleDescription("The picture to change.");
    });
  });

  it("renders mapped body asset inputs as a picker with the link under Advanced", () => {
    const onChange = vi.fn();
    render(
      <WorkflowInputs
        inputs={assetBodyInputs}
        json={JSON.stringify({ reference_image: "" })}
        onChange={onChange}
      />,
    );

    expect(screen.getByRole("button", { name: "Choose a file" })).toBeVisible();
    const link = screen.getByRole("textbox", {
      name: "Link, Library link or data URI",
    });
    fireEvent.change(link, {
      target: { value: "https://example.test/reference.png" },
    });
    expect(JSON.parse(onChange.mock.calls.at(-1)?.[0] ?? "{}")).toEqual({
      reference_image: "https://example.test/reference.png",
    });
  });

  it("disables guided controls while advanced JSON is malformed", () => {
    render(
      <WorkflowInputs inputs={inputs} json="{" onChange={() => undefined} technical />,
    );

    expect(
      screen.getByText(/^This is not valid JSON\. Check for a missing comma or quote\./),
    ).toBeVisible();
    expect(
      screen.getByRole("textbox", { name: /Prompt Required/ }),
    ).toBeDisabled();
  });

  it("disables guided controls while extension JSON is malformed", () => {
    render(
      <WorkflowInputs
        inputs={mappedInputs}
        mapping={mapping}
        json={JSON.stringify({ extensions: '{"com.azizam.workflow":' })}
        onChange={() => undefined}
        technical
      />,
    );

    expect(
      screen.getByText(
        "extensions must be valid JSON before using guided controls.",
      ),
    ).toBeVisible();
    fireEvent.click(screen.getByText("More options"));
    expect(screen.getByRole("spinbutton", { name: "Steps" })).toBeDisabled();
  });

  it("tells a member plainly, not in schema words, when the inputs are unreadable", () => {
    render(
      <WorkflowInputs inputs={inputs} json="{" onChange={() => undefined} />,
    );
    expect(
      screen.getByText(
        "This workflow's inputs could not be loaded. Ask the owner to check the workflow.",
      ),
    ).toBeVisible();
    expect(screen.queryByText(/JSON object/)).toBeNull();
  });

  it("puts required inputs first and folds optional ones under More options", () => {
    render(
      <WorkflowInputs
        inputs={inputs}
        json={JSON.stringify(workflowDefaults(inputs))}
        onChange={() => undefined}
        onFileChange={() => undefined}
      />,
    );
    const prompt = screen.getByRole("textbox", { name: /Prompt Required/ });
    const more = screen.getByText("More options").closest("details")!;
    expect(more).not.toHaveAttribute("open");
    expect(more.contains(prompt)).toBe(false);
    expect(more.contains(screen.getByRole("spinbutton", { name: "Steps" }))).toBe(true);
    expect(
      prompt.compareDocumentPosition(more) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("opens More options when an optional input has a problem", () => {
    render(
      <WorkflowInputs
        inputs={inputs}
        json={JSON.stringify(workflowDefaults(inputs))}
        onChange={() => undefined}
        onFileChange={() => undefined}
        problems={{ steps: "Steps must be a number" }}
      />,
    );
    expect(screen.getByText("More options").closest("details")).toHaveAttribute("open");
    expect(screen.getByText("Steps must be a number")).toBeVisible();
  });

  it("shows no More options when nothing is required", () => {
    render(
      <WorkflowInputs
        inputs={[{ name: "steps", type: "integer" }]}
        json="{}"
        onChange={() => undefined}
      />,
    );
    expect(screen.queryByText("More options")).toBeNull();
    expect(screen.getByRole("spinbutton", { name: "Steps" })).toBeVisible();
  });

  it("explains unsupported combined controls instead of editing them", () => {
    render(
      <WorkflowInputs
        inputs={unsupportedCombineInputs}
        json={JSON.stringify({ crop: "1,2" })}
        onChange={() => undefined}
      />,
    );

    expect(screen.getByRole("spinbutton", { name: "Left" })).toBeDisabled();
    expect(
      screen.getAllByText(
        "This setting cannot be changed here yet.",
      ),
    ).toHaveLength(2);
  });

  it("keeps object values out of the form and under Technical details", () => {
    render(
      <WorkflowInputs
        inputs={[{ name: "metadata", type: "object" }]}
        json={JSON.stringify({ metadata: { keep: true } })}
        onChange={() => undefined}
      />,
    );

    expect(screen.queryByRole("textbox", { name: "Metadata" })).toBeNull();
    expect(
      screen.getByText(
        "This workflow's inputs could not be loaded. Ask the owner to check the workflow.",
      ),
    ).toBeVisible();
    const details = screen.getByText("Technical details").closest("details")!;
    expect(details).not.toHaveAttribute("open");
    expect(details.querySelector("pre")).toHaveTextContent('"keep": true');
  });
});

it("allows required unsupported compound fields through Advanced JSON", () => {
  const inputs: WorkflowInput[] = [
    { name: "left", type: "integer", request_field: "crop", required: true },
    { name: "top", type: "integer", request_field: "crop", required: true },
  ];
  expect(parseWorkflowInputs('{"crop":"1,2","extra":true}', inputs)).toEqual({
    crop: "1,2",
    extra: true,
  });
});

describe("TM-12 optional inputs can return to unset", () => {
  const optional: WorkflowInput[] = [
    { name: "transparent_background", type: "boolean" },
    { name: "size", type: "string", enum: ["512x512", "1024x1024"] },
    { name: "mode", type: "string", enum: ["fast", "best"], required: true },
  ];

  function Harness({ onChange }: { onChange: (json: string) => void }) {
    const [json, setJson] = useState(
      JSON.stringify({ transparent_background: false, size: "1024x1024", mode: "fast" }),
    );
    return (
      <WorkflowInputs
        inputs={optional}
        json={json}
        onChange={(next) => {
          setJson(next);
          onChange(next);
        }}
      />
    );
  }

  it("omits a cleared optional boolean and says it is not set", async () => {
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    fireEvent.click(screen.getByText("More options"));
    expect(screen.getByText("Disabled")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Clear Transparent background" }));
    const last = JSON.parse(onChange.mock.calls.at(-1)?.[0] ?? "{}");
    expect(last).not.toHaveProperty("transparent_background");
    expect(screen.getByText("Not set")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Clear Transparent background" })).toBeNull();
  });

  it("omits an optional enum set to Not set; a required enum has no Not set", async () => {
    Element.prototype.scrollIntoView ??= () => undefined;
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    const size = screen.getByRole("combobox", { name: "Size" });
    size.focus();
    fireEvent.keyDown(size, { key: "Enter" });
    fireEvent.click(await screen.findByRole("option", { name: "Not set" }));
    const last = JSON.parse(onChange.mock.calls.at(-1)?.[0] ?? "{}");
    expect(last).not.toHaveProperty("size");
    expect(last.mode).toBe("fast");
    const mode = screen.getByRole("combobox", { name: /Mode Required/ });
    mode.focus();
    fireEvent.keyDown(mode, { key: "Enter" });
    expect(await screen.findByRole("option", { name: "best" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Not set" })).toBeNull();
  });
});

describe("a choice input shows its readable names", () => {
  const named: WorkflowInput[] = [
    {
      name: "mode",
      type: "string",
      enum: ["auto", "sync", "async"],
      required: true,
      choice_labels: { auto: "Automatic", async: "Return a job to check later" },
    },
  ];

  function Harness({ onChange }: { onChange: (json: string) => void }) {
    const [json, setJson] = useState(JSON.stringify({ mode: "auto" }));
    return (
      <WorkflowInputs
        inputs={named}
        json={json}
        onChange={(next) => {
          setJson(next);
          onChange(next);
        }}
      />
    );
  }

  it("shows each choice by its name, falls back to the value, and sends the value", async () => {
    Element.prototype.scrollIntoView ??= () => undefined;
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    const mode = screen.getByRole("combobox", { name: /Mode Required/ });
    expect(mode).toHaveTextContent("Automatic");
    mode.focus();
    fireEvent.keyDown(mode, { key: "Enter" });
    expect(await screen.findByRole("option", { name: "sync" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "async" })).toBeNull();
    fireEvent.click(screen.getByRole("option", { name: "Return a job to check later" }));
    expect(JSON.parse(onChange.mock.calls.at(-1)?.[0] ?? "{}")).toEqual({ mode: "async" });
    expect(mode).toHaveTextContent("Return a job to check later");
  });

  it("names the choices beside the values a typed request must use", () => {
    expect(() => parseWorkflowInputs(JSON.stringify({ mode: "later" }), named)).toThrow(
      "Mode must be one of: auto (Automatic), sync, async (Return a job to check later).",
    );
  });

  it("reads only the names the map itself holds, so a choice that shares a built-in object word shows as its value", () => {
    const inherited: WorkflowInput[] = [
      { name: "mode", type: "string", enum: ["constructor", "auto"], required: true, choice_labels: { auto: "Automatic" } },
    ];
    expect(() => parseWorkflowInputs(JSON.stringify({ mode: "later" }), inherited)).toThrow(
      "Mode must be one of: constructor, auto (Automatic).",
    );
  });
});
