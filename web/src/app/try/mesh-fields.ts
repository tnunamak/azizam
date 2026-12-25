import { isMediaInput } from "@/lib/workflow-media-input";
import { inputLabel } from "./workflow-input-meta";
import { enumDisplayNames, fileFieldOf, type WorkflowInput, type WorkflowInputMapping } from "./workflow-inputs";

/** One setting of the Photo to 3D form, as the workflow's own input description gives it. */
export type MeshField = {
  name: string;
  /** The multipart field the request carries it in. */
  part: string;
  label: string;
  hint?: string;
  /** The values on offer. Null for a box a person types in. */
  choices: { value: string; label: string }[] | null;
  /** The box takes a whole number, inside the workflow's bounds. */
  whole: boolean;
  minimum?: number;
  maximum?: number;
  /** The workflow's default. Empty leaves the field out of the request, so the service chooses. */
  initial: string;
};

/** What the Photo to 3D form is made of: all of it from the workflow the catalog lists. */
export type MeshFormSpec = {
  /** The multipart field the picture goes in. */
  picturePart: string;
  /** Shown in this order; a field with a default stands in the form, the others wait under "More options". */
  fields: MeshField[];
  /** The workflow the request names. Null for the first choice, which the gateway runs for a request that names none. */
  model: string | null;
};

type MeshWorkflow = { id: string; inputs: WorkflowInput[]; inputMapping?: WorkflowInputMapping };

/**
 * The words this panel has always used for two inputs, where the workflows' own words differ ("1024", not "Medium
 * detail"). Delete a row and the panel shows the workflow's words. Every other input shows its own.
 */
const PANEL_WORDS: Readonly<Record<string, { hint?: string }>> = {
  resolution: { hint: "Higher detail is slower." },
  bg_removal: {},
};

function meshField(input: WorkflowInput, mapping: WorkflowInputMapping | undefined): MeshField {
  const kept = Object.hasOwn(PANEL_WORDS, input.name) ? PANEL_WORDS[input.name] : null;
  const names = enumDisplayNames(kept ? { ...input, choice_labels: undefined } : input, input.enum ?? []);
  return {
    name: input.name,
    part: fileFieldOf(input, mapping),
    label: inputLabel(input, "other"),
    hint: kept ? kept.hint : input.help?.trim() || undefined,
    choices: input.enum?.length ? input.enum.map((value, index) => ({ value: String(value), label: names[index] })) : null,
    whole: input.type === "integer",
    minimum: input.minimum,
    maximum: input.maximum,
    initial: input.default == null ? "" : String(input.default),
  };
}

/**
 * The form of one 3D workflow. `first` is the one the gateway runs for a request that names none. The settings that a
 * workflow shares with the first one keep the first one's order, so they do not move when a link opens another workflow.
 */
export function meshFormSpec(workflow: MeshWorkflow, first: MeshWorkflow): MeshFormSpec {
  const picture = workflow.inputs.find((input) => input.required && isMediaInput(input));
  const order = first.inputs.map((input) => input.name);
  const place = (input: WorkflowInput) => (order.includes(input.name) ? order.indexOf(input.name) : order.length);
  return {
    picturePart: picture ? fileFieldOf(picture, workflow.inputMapping) : "image",
    fields: workflow.inputs
      // The 3D route reads text, whole numbers and pick-lists of them.
      .filter((input) => !input.ignored && input.accepted !== false && !isMediaInput(input) && ["string", "integer"].includes(input.type))
      .toSorted((a, b) => place(a) - place(b))
      .map((input) => meshField(input, workflow.inputMapping)),
    model: workflow.id === first.id ? null : workflow.id,
  };
}

/** What a field holds. A pick that this workflow does not offer (the form can change workflow) gives way to the default. */
export function meshFieldValue(field: MeshField, values: Readonly<Record<string, string>>): string {
  const value = values[field.name] ?? field.initial;
  return !value || !field.choices || field.choices.some((choice) => choice.value === value) ? value : field.initial;
}

/** A client-side check of a number box, so a bad number never leaves the page. Empty lets the service choose. */
export function meshFieldProblem(field: MeshField, text: string): string | null {
  const typed = text.trim();
  if (!field.whole || field.choices || !typed) return null;
  const value = Number(typed);
  const { minimum, maximum } = field;
  const inside = value >= (minimum ?? -Infinity) && value <= (maximum ?? Infinity);
  if (/^-?\d+$/.test(typed) && Number.isSafeInteger(value) && inside) return null;
  const range =
    minimum !== undefined && maximum !== undefined
      ? ` from ${minimum} to ${maximum}`
      : minimum !== undefined
        ? ` of ${minimum} or more`
        : maximum !== undefined
          ? ` of ${maximum} or less`
          : "";
  return `Enter a whole number${range}, or leave it empty.`;
}

/** The multipart body the route takes. A setting left empty is left out, so the service chooses. */
export function meshForm(spec: MeshFormSpec, image: File, values: Readonly<Record<string, string>>): FormData {
  const form = new FormData();
  form.append(spec.picturePart, image);
  for (const field of spec.fields) {
    const value = meshFieldValue(field, values).trim();
    if (value) form.append(field.part, value);
  }
  if (spec.model) form.append("model", spec.model);
  return form;
}
