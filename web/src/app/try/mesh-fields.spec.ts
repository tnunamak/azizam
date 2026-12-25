import { describe, expect, test } from "vitest";
import { meshFieldProblem, meshForm, meshFormSpec } from "./mesh-fields";
import type { WorkflowInput } from "./workflow-inputs";

const picture = (name: string): WorkflowInput => ({ name, type: "string", required: true, asset: true, media_type: "image/*", label: "picture" });
const seed: WorkflowInput = { name: "seed", type: "integer", minimum: 0, maximum: 4294967295, label: "variation number" };
const detail: WorkflowInput = {
  name: "resolution", type: "integer", enum: [512, 1024, 1536], default: 1024, label: "detail",
  choice_labels: { "1024": "Medium detail" }, help: "Geometry resolution. Higher is slower.",
};
const first = { id: "mesh.generate.one", inputs: [picture("image"), detail, seed] };

/** A 3D workflow with no input name in common with any the panel was written for. */
const invented = {
  id: "mesh.generate.invented",
  inputs: [
    { name: "salt", type: "integer", minimum: -5, maximum: 5 },
    { name: "wire_options", type: "object" },
    { name: "engine_only", type: "string", accepted: false, ignored: true },
    { name: "quality", type: "string", enum: ["fast", "best"], default: "fast", choice_labels: { best: "Best, slow" }, help: "How long it may take." },
    picture("photo"),
  ] satisfies WorkflowInput[],
  inputMapping: { photo: { in: "file" as const, field: "source" }, salt: { in: "form" as const, field: "salt" }, quality: { in: "form" as const, field: "mode" } },
};
const file = new File(["x"], "mug.png", { type: "image/png" });
const entries = (form: FormData) => [...form.entries()].map(([name, value]) => [name, value instanceof File ? value.name : value]);

describe("the form of a workflow", () => {
  test("an unfamiliar workflow shows its own settings, names, defaults and bounds", () => {
    const spec = meshFormSpec(invented, invented);
    expect(spec.fields).toEqual([
      { name: "salt", part: "salt", label: "Salt", hint: undefined, choices: null, whole: true, minimum: -5, maximum: 5, initial: "" },
      {
        name: "quality", part: "mode", label: "Quality", hint: "How long it may take.", whole: false,
        choices: [{ value: "fast", label: "fast" }, { value: "best", label: "Best, slow" }],
        minimum: undefined, maximum: undefined, initial: "fast",
      },
    ]);
    expect(entries(meshForm(spec, file, { salt: " -3 " }))).toEqual([["source", "mug.png"], ["salt", "-3"], ["mode", "fast"], ["model", "mesh.generate.invented"]]);
  });

  test("the request names the workflow whose form it is, the first choice too", () => {
    expect(entries(meshForm(meshFormSpec(first, first), file, {}))).toEqual([["image", "mug.png"], ["resolution", "1024"], ["model", "mesh.generate.one"]]);
    expect(entries(meshForm(meshFormSpec(invented, first), file, {})).at(-1)).toEqual(["model", "mesh.generate.invented"]);
  });

  test("settings shared with the first choice keep its order, and new ones follow", () => {
    const second = { id: "mesh.generate.two", inputs: [{ name: "extra", type: "string" }, seed, picture("image"), detail] };
    expect(meshFormSpec(second, first).fields.map((field) => field.name)).toEqual(["resolution", "seed", "extra"]);
  });

  test("a pick that the workflow does not offer gives way to its default", () => {
    expect(entries(meshForm(meshFormSpec(first, first), file, { resolution: "2048" }))).toEqual([["image", "mug.png"], ["resolution", "1024"], ["model", "mesh.generate.one"]]);
  });

  test("a setting a person empties is left out", () => {
    expect(entries(meshForm(meshFormSpec(first, first), file, { resolution: "" }))).toEqual([["image", "mug.png"], ["model", "mesh.generate.one"]]);
  });
});

describe("a number box", () => {
  const field = meshFormSpec(first, first).fields.find((item) => item.name === "seed")!;
  test.each(["", "   ", "0", "42", " 4294967295 "])("accepts %j", (text) => {
    expect(meshFieldProblem(field, text)).toBeNull();
  });
  test.each(["-1", "1.5", "4294967296", "abc", "1e3"])("refuses %j", (text) => {
    expect(meshFieldProblem(field, text)).toBe("Enter a whole number from 0 to 4294967295, or leave it empty.");
  });
  test.each([
    [{ minimum: 3 }, "2", "Enter a whole number of 3 or more, or leave it empty."],
    [{ maximum: 3 }, "4", "Enter a whole number of 3 or less, or leave it empty."],
    [{}, "x", "Enter a whole number, or leave it empty."],
  ])("names only the bounds the workflow declares (%j)", (bounds, text, message) => {
    expect(meshFieldProblem({ ...field, minimum: undefined, maximum: undefined, ...bounds }, text)).toBe(message);
  });
});
