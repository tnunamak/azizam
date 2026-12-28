"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { AlertCircle } from "lucide-react";
import { cn } from "@/lib/cn";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import {
  assetIdFromPasted,
  inputHint,
  inputLabel,
  inputPlaceholder,
  isPlausibleMediaReference,
  missingMessage,
  type OutputKind,
} from "./workflow-input-meta";
import { MediaInput } from "@/components/media-input/media-input";
import { hasRemovedPart, withoutRemovedParts } from "@/lib/request-history";
import { isMediaInput, mediaKindOf } from "@/lib/workflow-media-input";

type WorkflowItemProperty = {
  type?: string;
  label?: string;
  help?: string;
  enum?: unknown[];
  choice_labels?: Record<string, string>;
  minimum?: number;
  maximum?: number;
  default?: unknown;
  required?: boolean;
};

export type WorkflowInput = {
  name: string;
  type: string;
  description?: string;
  request_field?: string;
  applies?: string;
  required?: boolean;
  default?: unknown;
  enum?: unknown[];
  minimum?: number;
  maximum?: number;
  max_items?: number;
  items?: { type?: string; properties?: Record<string, WorkflowItemProperty> };
  accepted?: boolean;
  ignored?: boolean;
  /** The gateway marks media inputs; their `type` is still "string". */
  asset?: boolean;
  /** The media kind the catalog declares for an asset input, such as "image/*". */
  media_type?: string;
  accepted_media_types?: string[];
  /** The manifest's short name for the input, as a noun ("a face photo"). */
  label?: string;
  /** The manifest's one plain sentence about the input. */
  help?: string;
  choice_labels?: Record<string, string>;
};

export type WorkflowInputsProps = {
  inputs: WorkflowInput[];
  json: string;
  onChange: (json: string) => void;
  mapping?: WorkflowInputMapping;
  /** What the workflow makes; picks the words ("Describe the video"). */
  outputKind?: OutputKind;
  /** Plain messages by input name, shown under the field. */
  problems?: Record<string, string>;
  /** Files chosen for multipart inputs, keyed by input name (fields may repeat). */
  files?: Record<string, File | null>;
  onFileChange?: (inputName: string, file: File | null) => void;
  /** Show the technical mapping (field names, types) in a disclosure: owners only. */
  technical?: boolean;
};

type JsonObject = Record<string, unknown>;
export type WorkflowInputMapping = Record<
  string,
  {
    in?: "body" | "form" | "extension" | "file" | "file+extension" | "none";
    field?: string;
    combine?: string[];
  }
>;

const FILE_TYPES = new Set([
  "file",
  "image",
  "audio",
  "video",
  "binary",
  "upload",
]);

export function parseWorkflowInputs(
  json: string,
  inputs: WorkflowInput[] = [],
  mapping: WorkflowInputMapping = {},
): JsonObject {
  let parsed: unknown;
  try {
    parsed = JSON.parse(json || "{}");
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    throw new Error(
      `This is not valid JSON. Check for a missing comma or quote. (${detail})`,
    );
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("Workflow inputs must be a JSON object.");
  }
  const values = parsed as JsonObject;
  validateExtensionEnvelope(requestRoot(values));
  for (const input of inputs) {
    if (
      isFileInput(input, mapping) ||
      input.ignored ||
      input.accepted === false ||
      isUnsupportedCombinedInput(input, inputs, mapping)
    ) {
      continue;
    }
    const value = readWorkflowInputValue(values, inputs, input, mapping);
    if (
      value === undefined ||
      value === null ||
      (typeof value === "string" && !value.trim())
    ) {
      if (input.required) {
        throw new Error(`${named(input)} is required.`);
      }
      continue;
    }
    validateWorkflowInputValue(input, value, mapping);
  }
  return values;
}

export function workflowDefaults(
  inputs: WorkflowInput[],
  example: JsonObject = {},
  mapping: WorkflowInputMapping = {},
): JsonObject {
  const values = cloneJsonObject(example);
  // The catalog's example body shows the request's shape. Its values are
  // made up ("value", seed 0, a one-second clip), so a form that starts from
  // them sends text the person never wrote. Only what the manifest declares,
  // a default or a fixed choice, is a starting value.
  for (const input of inputs) {
    if (isFileInput(input, mapping)) {
      const target = inputTarget(input, mapping);
      const root = requestRoot(values);
      delete root[target.field];
      if (target.in === "file+extension") {
        setExtensionValue(root, target.field, undefined);
      }
      continue;
    }
    if (input.ignored || input.accepted === false) continue;
    // A single enum value is fixed protocol; every editable example is cleared.
    if (input.enum?.length === 1 && input.default === undefined) continue;
    setWorkflowInputValue(values, inputs, input, undefined, mapping);
  }
  for (const input of inputs) {
    if (isFileInput(input, mapping)) continue;
    const fixedChoice = input.required === true && !input.ignored && input.accepted !== false && input.enum?.length === 1
      ? input.enum[0]
      : undefined;
    const startingValue = input.default === undefined ? fixedChoice : input.default;
    if (startingValue !== undefined && readWorkflowInputValue(values, inputs, input, mapping) === undefined) {
      setWorkflowInputValue(values, inputs, input, startingValue, mapping);
    }
  }
  return values;
}

/**
 * Puts a request that was sent before into a form's values: each input is read from the place where a run writes it. A
 * form sends text only, so numbers and switches are read back by the input's type. Files and fixed values are not filled
 * in. An input that was not sent, or that the history removed (keys, parts of links), is left empty: its start value
 * would look like a choice the person made. Only a required input that was not sent keeps its start value.
 */
export function fillFromRequest(
  values: JsonObject,
  inputs: WorkflowInput[],
  request: JsonObject,
  mapping: WorkflowInputMapping = {},
) {
  for (const input of inputs) {
    if (isFileInput(input, mapping) || input.ignored || input.accepted === false || input.enum?.length === 1) continue;
    let raw: unknown;
    let sent: unknown;
    try {
      raw = readWorkflowInputValue(request, inputs, input, mapping);
      sent = sentValue(input, raw);
    } catch {
      sent = undefined; // A part of the request that cannot be read.
    }
    if (raw === undefined && input.required) continue;
    // Clearing what is empty already would leave the empty holders of its place in the request.
    if (sent === undefined && readWorkflowInputValue(values, inputs, input, mapping) === undefined) continue;
    setWorkflowInputValue(values, inputs, input, sent, mapping);
  }
}

function sentValue(input: WorkflowInput, value: unknown): unknown {
  if (value === null || value === undefined) return undefined;
  if (typeof value !== "string") return hasRemovedPart(value) ? undefined : value;
  const type = normalizedType(input);
  const text = withoutRemovedParts(value).trim();
  if (!text) return undefined;
  if (type === "number" || type === "integer") return Number.isFinite(Number(text)) ? Number(text) : undefined;
  if (type === "boolean") return text === "true" ? true : text === "false" ? false : undefined;
  if (type === "array" || type === "object") return JSON.parse(text);
  return hasRemovedPart(value) ? text : value;
}

/**
 * What is missing or unusable before Run sends anything, by input name, in
 * words a member can act on. Unreadable JSON is reported by the form itself.
 */
export function workflowInputProblems(
  json: string,
  inputs: WorkflowInput[],
  mapping: WorkflowInputMapping = {},
  output: OutputKind = "other",
  files: Record<string, File | null> = {},
): Record<string, string> {
  let values: JsonObject;
  try {
    values = parseWorkflowInputs(json);
  } catch {
    return {};
  }
  const problems: Record<string, string> = {};
  for (const input of inputs) {
    if (input.ignored || input.accepted === false) continue;
    if (isFileInput(input, mapping)) {
      if (input.required && !files[input.name]) {
        problems[input.name] = missingMessage(input, output);
      }
      continue;
    }
    if (isUnsupportedCombinedInput(input, inputs, mapping)) continue;
    const value = readWorkflowInputValue(values, inputs, input, mapping);
    const empty =
      value === undefined ||
      value === null ||
      (typeof value === "string" && !value.trim());
    if (empty) {
      if (input.required) problems[input.name] = missingMessage(input, output);
    } else if (
      isMediaBodyInput(input, mapping) &&
      !(typeof value === "string" && isPlausibleMediaReference(value))
    ) {
      problems[input.name] = missingMessage(input, output);
    } else {
      try {
        validateWorkflowInputValue(input, value, mapping);
      } catch (error) {
        problems[input.name] = error instanceof Error ? error.message : String(error);
      }
    }
  }
  return problems;
}

export function WorkflowInputs({
  inputs,
  json,
  onChange,
  mapping = {},
  outputKind = "other",
  problems = {},
  files = {},
  onFileChange,
  technical = false,
}: WorkflowInputsProps) {
  const currentJson = useRef(json);
  useEffect(() => {
    currentJson.current = json;
  }, [json]);
  if (!inputs.length) return null;
  const values = safeObject(json);
  const parseError = values.ok ? null : values.error;
  const current = values.ok ? values.value : {};
  // A member sees what they can set. Inputs the gateway fills in or ignores
  // are listed with the rest under Technical details.
  const settable = inputs.filter(
    (input) => !input.ignored && input.accepted !== false,
  );
  // What is needed comes first. The optional inputs wait under "More options",
  // so Run sits right after what the workflow needs. With nothing required,
  // the options are the form and stay open.
  const required = settable.filter((input) => input.required);
  const optional = settable.filter((input) => !input.required);
  const folded = required.length > 0 ? optional : [];
  const visible = required.length > 0 ? required : optional;
  const foldedProblem = folded.some((input) => problems[input.name]);

  function update(input: WorkflowInput, value: unknown) {
    const latest = safeObject(currentJson.current);
    if (!latest.ok) return;
    const next = cloneJsonObject(latest.value);
    setWorkflowInputValue(next, inputs, input, value, mapping);
    currentJson.current = JSON.stringify(next, null, 2);
    onChange(currentJson.current);
  }

  function control(input: WorkflowInput) {
    return (
      <WorkflowInputControl
        key={input.name}
        input={input}
        value={readWorkflowInputValue(current, inputs, input, mapping)}
        disabled={
          Boolean(parseError) ||
          isUnsupportedCombinedInput(input, inputs, mapping)
        }
        fileInput={isFileInput(input, mapping)}
        file={files[input.name] ?? null}
        onFileChange={
          onFileChange &&
          ((file) => onFileChange(input.name, file))
        }
        mediaInput={isMediaBodyInput(input, mapping)}
        outputKind={outputKind}
        problem={problems[input.name]}
        detail={technical ? technicalDetail(input, mapping) : undefined}
        unsupportedCombined={isUnsupportedCombinedInput(
          input,
          inputs,
          mapping,
        )}
        onChange={(value) => update(input, value)}
      />
    );
  }

  return (
    <div className="rounded-lg border">
      <div className="border-b p-3">
        <h2 className="text-sm font-medium">Inputs</h2>
        {parseError && (
          <p className="text-destructive mt-2 flex items-center gap-2 text-xs">
            <AlertCircle aria-hidden="true" className="size-3.5" />
            {technical ? parseError : UNLOADED_INPUTS}
          </p>
        )}
      </div>
      <div className="grid gap-3 p-3 md:grid-cols-2">
        {visible.map(control)}
      </div>
      {folded.length > 0 && (
        <details className="border-t px-3" open={foldedProblem || undefined}>
          <summary className="min-h-11 cursor-pointer py-3 text-sm font-medium">
            More options
          </summary>
          <div className="grid gap-3 pb-3 md:grid-cols-2">
            {folded.map(control)}
          </div>
        </details>
      )}
    </div>
  );
}

function WorkflowInputControl({
  input,
  value,
  disabled: parentDisabled = false,
  fileInput = false,
  file = null,
  onFileChange,
  mediaInput = false,
  outputKind,
  problem,
  detail,
  unsupportedCombined = false,
  onChange,
}: {
  input: WorkflowInput;
  value: unknown;
  disabled?: boolean;
  fileInput?: boolean;
  file?: File | null;
  onFileChange?: (file: File | null) => void;
  mediaInput?: boolean;
  outputKind: OutputKind;
  problem?: string;
  /** Owners only: where the value goes and what it accepts. Shown under the input's own hint. */
  detail?: string;
  unsupportedCombined?: boolean;
  onChange: (value: unknown) => void;
}) {
  const id = `workflow-input-${input.name}`;
  const text = inputLabel(input, outputKind);
  const label = input.required ? `${text} Required` : text;
  const hint = unsupportedCombined
    ? "This setting cannot be changed here yet."
    : inputHint(input, outputKind);
  const errorId = problem ? `${id}-error` : undefined;
  const hintId = hint ? `${id}-hint` : undefined;
  // The helper line, then the problem: both are what the control says about itself.
  const describedBy = [hintId, errorId].filter(Boolean).join(" ") || undefined;
  const disabled = parentDisabled || isUnsupportedValue(value);
  // An asset the catalog does not type is a picture, as for body inputs
  // below; a generic file ("binary") gets a plain file chooser.
  const kind =
    mediaKindOf(input) ??
    (input.asset === true || normalizedType(input) === "asset" ? "image" : null);
  const header = (
    <span className="flex items-center justify-between gap-3">
      <span className="min-w-0">
        <span className="font-medium" id={`${id}-label`}>
          {text}
        </span>
        {input.required && (
          <span className="text-muted-foreground ml-1">Required</span>
        )}
      </span>
    </span>
  );
  // The helper line is what the control says to a person. Where the value goes and how it is sent is a builder's
  // detail: an owner gets it in a folded disclosure after the control, never in the helper line.
  const hintLine = hint ? (
    <span id={hintId} className="text-muted-foreground text-xs">
      {hint}
    </span>
  ) : null;
  const detailLine = detail ? (
    <details data-slot="input-detail" className="text-muted-foreground text-xs">
      <summary className="min-h-8 cursor-pointer py-1">API details</summary>
      <span className="block">{detail}</span>
    </details>
  ) : null;
  const problemLine = problem ? (
    <span
      id={errorId}
      role="alert"
      className="text-destructive flex items-center gap-1.5 text-xs"
    >
      <AlertCircle aria-hidden="true" className="size-3.5 shrink-0" />
      {problem}
    </span>
  ) : null;
  const wrapper = `flex min-w-0 flex-col gap-2 text-sm ${
    (input.type === "string" && !input.enum?.length) || mediaInput || fileInput
      ? "md:col-span-2"
      : ""
  }`;

  if (normalizedType(input) === "array" && !fileInput && !mediaInput) {
    const properties = arrayProperties(input);
    const rows = arrayRows(value);
    return (
      <div role="group" aria-labelledby={`${id}-label`} aria-describedby={describedBy}
        className={`${wrapper} md:col-span-2`}>
        {header}
        {hintLine}
        {properties && rows ? (
          <WorkflowArrayRows id={id} label={text} rows={rows} properties={properties}
            max={arrayMaximum(input)} disabled={parentDisabled} onChange={onChange}
            outputKind={outputKind} />
        ) : unloadedControl(id, value)}
        {problemLine}
        {detailLine}
      </div>
    );
  }

  // One control per picture: a file part gets the same picker as a picture
  // sent inside the request, never a text box plus a second upload control.
  if (fileInput && onFileChange && !parentDisabled) {
    return (
      <div role="group" aria-labelledby={`${id}-label`} className={wrapper}>
        {header}
        {hintLine}
        <MediaInput
          id={id}
          label={text}
          // A file input the catalog does not type takes any file, and has
          // no Library to offer.
          kind={kind}
          file={file}
          invalid={Boolean(problem)}
          required={input.required}
          describedBy={describedBy}
          onFileChange={onFileChange}
        />
        {problemLine}
        {detailLine}
      </div>
    );
  }

  if (mediaInput && !disabled) {
    return (
      <div role="group" aria-labelledby={`${id}-label`} className={wrapper}>
        {header}
        {hintLine}
        <MediaInput
          id={id}
          label={text}
          // A media input the catalog does not type is a picture: the
          // only kind Try's workflows take without saying so.
          kind={mediaKindOf(input) ?? "image"}
          normalizeReference={assetIdFromPasted}
          value={typeof value === "string" ? value : undefined}
          invalid={Boolean(problem)}
          required={input.required}
          describedBy={describedBy}
          onChange={onChange}
        />
        {problemLine}
        {detailLine}
      </div>
    );
  }

  return (
    <div className={wrapper}>
      <label className="flex min-w-0 flex-col gap-2">
        {header}
        {controlFor(input, id, label, value, disabled || fileInput, fileInput, onChange, {
          placeholder: inputPlaceholder(input, outputKind),
          invalid: Boolean(problem),
          describedBy,
        })}
        {hintLine}
        {problemLine}
      </label>
      {detailLine}
    </div>
  );
}

// Short one-line values keep the compact field and submit on Enter. Long or
// multi-line values (a pasted paragraph) get a growing field so no line is hidden.
function isShortSingleLine(value: string) {
  return value.length <= 80 && !value.includes("\n");
}

const UNLOADED_INPUTS =
  "This workflow's inputs could not be loaded. Ask the owner to check the workflow.";

// An example in a field must not read as something already typed.
const PLACEHOLDER_CLASS = "placeholder:italic placeholder:opacity-80";

function isObjectRow(value: unknown): value is JsonObject {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function arrayProperties(input: WorkflowInput): WorkflowInput[] | null {
  const properties = input.items?.properties;
  if (input.items?.type !== "object" || !isObjectRow(properties)) return null;
  const fields: WorkflowInput[] = [];
  for (const [name, field] of Object.entries(properties)) {
    if (!isObjectRow(field) || !["string", "number", "integer", "boolean"].includes(field.type ?? ""))
      return null;
    fields.push({ ...field, name, type: field.type! });
  }
  return fields.length ? fields : null;
}

function arrayRows(value: unknown): JsonObject[] | null {
  if (value == null) return [];
  return Array.isArray(value) && value.every(isObjectRow) ? value : null;
}

function arrayMaximum(input: WorkflowInput): number | undefined {
  const max = input.max_items;
  return typeof max === "number" && Number.isSafeInteger(max) && max >= 0 ? max : undefined;
}

function unloadedControl(id: string, value: unknown) {
  return (
    <div id={id} className="space-y-1.5">
      <p className="text-muted-foreground text-xs">{UNLOADED_INPUTS}</p>
      <details className="text-xs">
        <summary className="min-h-11 cursor-pointer py-3">Technical details</summary>
        <pre className="bg-muted/40 overflow-x-auto rounded-md p-2">
          {JSON.stringify(value, null, 2)}
        </pre>
      </details>
    </div>
  );
}

function WorkflowArrayRows({
  id, label, rows, properties, max, disabled, onChange, outputKind,
}: {
  id: string;
  label: string;
  rows: JsonObject[];
  properties: WorkflowInput[];
  max?: number;
  disabled: boolean;
  onChange: (value: unknown) => void;
  outputKind: OutputKind;
}) {
  const limit = max !== undefined && rows.length >= max;
  const write = (next: JsonObject[]) => onChange(next.length ? next : undefined);
  const [rowKeys, setRowKeys] = useState<string[]>([]);
  const nextKey = useRef(0);
  const group = useRef<HTMLDivElement>(null);
  const pendingFocus = useRef<{ key: string; count: number } | null>(null);
  // Keep row identity in this control; it is not part of submitted JSON.
  const keys = rows.map((_, i) => rowKeys[i] ?? `existing-${i}`);
  useLayoutEffect(() => {
    const pending = pendingFocus.current;
    if (!pending || rows.length !== pending.count) return;
    const target = Array.from(group.current?.querySelectorAll<HTMLElement>("[data-array-focus]") ?? [])
      .find((element) => element.dataset.arrayFocus === pending.key);
    pendingFocus.current = null;
    target?.focus();
  });
  const add = () => {
    if (disabled || limit) return;
    const key = `added-${nextKey.current++}`;
    pendingFocus.current = { key, count: rows.length + 1 };
    setRowKeys([...keys, key]);
    write([...rows, Object.fromEntries(properties
      .filter((field) => field.default !== undefined)
      .map((field) => [field.name, field.default]))]);
  };
  const remove = (index: number) => {
    const remainingKeys = keys.filter((_, i) => i !== index);
    pendingFocus.current = {
      key: remainingKeys[index] ?? remainingKeys[index - 1] ?? "add",
      count: remainingKeys.length,
    };
    setRowKeys(remainingKeys);
    write(rows.filter((_, i) => i !== index));
  };
  return (
    <div ref={group} className="contents">
      {rows.map((row, index) => (
        <fieldset key={keys[index]} data-array-focus={keys[index]} tabIndex={-1}
          className="min-w-0 rounded-md border p-3">
          <legend className="px-1 text-xs font-medium">Row {index + 1}</legend>
          <div className="grid gap-3 sm:grid-cols-2">
            {properties.map((field, position) => {
              const fieldId = `${id}-${index + 1}-${position + 1}`;
              const fieldLabel = inputLabel(field, outputKind);
              return (
                <div key={field.name} className="flex min-w-0 flex-col gap-2">
                  <label htmlFor={fieldId}>{fieldLabel}</label>
                  {controlFor(field, fieldId, `${fieldLabel}, row ${index + 1}`,
                    Object.hasOwn(row, field.name) ? row[field.name] : undefined,
                    disabled, false, (value) => {
                      const updated = { ...row, [field.name]: value };
                      if (value === undefined) delete updated[field.name];
                      write(rows.map((item, i) => i === index ? updated : item));
                    }, { touch: true, describedBy: field.help ? `${fieldId}-hint` : undefined })}
                  {field.help && <span id={`${fieldId}-hint`} className="text-muted-foreground text-xs">{field.help}</span>}
                </div>
              );
            })}
          </div>
          <Button type="button" variant="ghost" className="mt-2 min-h-11"
            aria-label={`Remove ${label} row ${index + 1}`} disabled={disabled}
            onClick={() => remove(index)}>
            Remove row {index + 1}
          </Button>
        </fieldset>
      ))}
      {max === 0 ? (
        <p className="text-muted-foreground text-xs">No items are available.</p>
      ) : (
        <>
          <Button type="button" variant="outline" className="min-h-11 self-start"
            aria-label={`Add ${label}`} disabled={disabled || limit}
            aria-describedby={limit ? `${id}-limit` : undefined}
            data-array-focus="add" onClick={add}>
            Add {label}
          </Button>
          {limit && <p id={`${id}-limit`} className="text-muted-foreground text-xs">You can add up to {max} {max === 1 ? "item" : "items"}.</p>}
        </>
      )}
    </div>
  );
}

type ControlExtras = {
  placeholder?: string;
  touch?: boolean;
  invalid?: boolean;
  describedBy?: string;
};

function controlFor(
  input: WorkflowInput,
  id: string,
  label: string,
  value: unknown,
  disabled: boolean,
  fileInput: boolean,
  onChange: (value: unknown) => void,
  extras: ControlExtras = {},
) {
  const type = normalizedType(input);
  const aria = {
    "aria-label": label,
    "aria-required": input.required || undefined,
    "aria-invalid": extras.invalid || undefined,
    "aria-describedby": extras.describedBy,
  };
  if (fileInput) {
    // Only when no picker is wired up (the page always wires one).
    return <Input id={id} disabled value="" {...aria} readOnly />;
  }
  if (isUnsupportedValue(value)) return unloadedControl(id, value);
  if (input.enum?.length) {
    const options = input.enum;
    const displayNames = enumDisplayNames(input, options);
    const selected = options.indexOf(value);
    return (
      <Select
        value={selected < 0 ? (value === undefined && !input.required ? UNSET : "") : enumOptionId(selected)}
        disabled={disabled}
        onValueChange={(next) => {
          // Radix can emit an empty value when its hidden form input resets.
          if (next === UNSET && !input.required) onChange(undefined);
          else {
            const index = options.findIndex((_, optionIndex) => enumOptionId(optionIndex) === next);
            if (index >= 0) onChange(options[index]);
          }
        }}
      >
        <SelectTrigger id={id} className={cn("w-full", extras.touch && "min-h-11")} {...aria}>
          <SelectValue placeholder="Choose a value" />
        </SelectTrigger>
        <SelectContent>
          {!input.required && <SelectItem value={UNSET}>Not set</SelectItem>}
          {options.map((_option, index) => (
            <SelectItem key={enumOptionId(index)} value={enumOptionId(index)}>
              {displayNames[index]}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    );
  }
  if (type === "boolean") {
    return (
      <span className="flex min-h-11 items-center gap-3">
        <Checkbox
          id={id}
          {...aria}
          className={extras.touch ? "min-h-11 min-w-11" : undefined}
          checked={value === true}
          disabled={disabled}
          onCheckedChange={(checked) => onChange(checked === true)}
        />
        <span className="text-muted-foreground text-xs">
          {value === true ? "Enabled" : value === false ? "Disabled" : "Not set"}
        </span>
        {!input.required && typeof value === "boolean" && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className={extras.touch ? "min-h-11" : undefined}
            disabled={disabled}
            aria-label={`Clear ${label}`}
            onClick={() => onChange(undefined)}
          >
            Clear
          </Button>
        )}
      </span>
    );
  }
  if (type === "number" || type === "integer") {
    return (
      <Input
        id={id}
        {...aria}
        type="number"
        inputMode={type === "integer" ? "numeric" : "decimal"}
        step={type === "integer" ? 1 : "any"}
        min={input.minimum}
        max={input.maximum}
        placeholder={extras.placeholder}
        className={cn(PLACEHOLDER_CLASS, extras.touch && "min-h-11")}
        disabled={disabled}
        value={numberDisplay(value)}
        onChange={(event) => {
          const next = event.currentTarget.value;
          onChange(next === "" ? undefined : Number(next));
        }}
      />
    );
  }
  return (
    <Textarea
      id={id}
      rows={1}
      className={cn(
        PLACEHOLDER_CLASS,
        extras.touch && "min-h-11",
        isShortSingleLine(String(value ?? "")) && "min-h-11 resize-none py-1 shadow-none",
        // An empty field sizes to its example instead: one line looks the same, and an example that wraps on a
        // narrow field shows its second line instead of having it cut off.
        isShortSingleLine(String(value ?? "")) &&
          (String(value ?? "") !== "" || !extras.placeholder) &&
          "h-11 field-sizing-fixed",
      )}
      {...aria}
      placeholder={extras.placeholder}
      disabled={disabled}
      value={String(value ?? "")}
      onChange={(event) => onChange(event.currentTarget.value)}
      onKeyDown={(event) => {
        if (
          event.key === "Enter" &&
          !event.nativeEvent.isComposing &&
          isShortSingleLine(event.currentTarget.value)
        ) {
          event.preventDefault();
          event.currentTarget.form
            ?.querySelector<HTMLButtonElement>('button[type="submit"]')
            ?.click();
        }
      }}
    />
  );
}

function validateWorkflowInputValue(
  input: WorkflowInput,
  value: unknown,
  mapping: WorkflowInputMapping,
) {
  const type = normalizedType(input);
  if (type === "array") {
    const properties = arrayProperties(input);
    if (!properties) return;
    const rows = arrayRows(value);
    if (!rows) throw new Error(`${named(input)} must be a list of records.`);
    const max = arrayMaximum(input);
    if (max !== undefined && rows.length > max)
      throw new Error(`${named(input)} allows at most ${max} items.`);
    for (const [index, row] of rows.entries()) {
      for (const field of properties) {
        const label = `${named(field)}, row ${index + 1}`;
        if (!Object.hasOwn(row, field.name)) {
          if (field.required) throw new Error(`${label} is required.`);
          continue;
        }
        const entry = row[field.name];
        if (field.required && (entry == null || (typeof entry === "string" && !entry.trim()))) {
          throw new Error(`${label} is required.`);
        }
        validateWorkflowInputValue({ ...field, label }, entry, {});
      }
    }
    return;
  }
  if (input.enum && !input.enum.includes(value)) {
    // A typed request must use the values; the names say what each one means.
    const choices = input.enum.map((option) => {
      const name = choiceName(input, option);
      return name ? `${String(option)} (${name})` : String(option);
    });
    throw new Error(`${named(input)} must be one of: ${choices.join(", ")}.`);
  }
  if (type === "string" && typeof value !== "string") {
    throw new Error(`${named(input)} must be text.`);
  }
  if (
    isMediaBodyInput(input, mapping) &&
    !(typeof value === "string" && isPlausibleMediaReference(value))
  ) {
    throw new Error(`${named(input)} needs a file, a link or a Library picture.`);
  }
  if (type === "boolean" && typeof value !== "boolean") {
    throw new Error(`${named(input)} must be on or off.`);
  }
  if (type === "number" || type === "integer") {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      throw new Error(`${named(input)} must be a number.`);
    }
    if (type === "integer" && !Number.isInteger(value)) {
      throw new Error(`${named(input)} must be a whole number.`);
    }
    if (type === "integer" && !Number.isSafeInteger(value)) {
      throw new Error(`${named(input)} is too large to send exactly.`);
    }
    if (input.minimum !== undefined && value < input.minimum) {
      throw new Error(`${named(input)} must be at least ${input.minimum}.`);
    }
    if (input.maximum !== undefined && value > input.maximum) {
      throw new Error(`${named(input)} must be at most ${input.maximum}.`);
    }
  }
}

export function setWorkflowInputValue(
  object: JsonObject,
  inputs: WorkflowInput[],
  input: WorkflowInput,
  value: unknown,
  mapping: WorkflowInputMapping = {},
) {
  const target = inputTarget(input, mapping);
  if (!target.field || target.in === "none" || target.in === "file") return;
  const root = requestRoot(object);
  if (target.in === "extension" || target.in === "file+extension") {
    if (target.in === "file+extension" && isFileInput(input, mapping)) return;
    setExtensionValue(root, target.field, value);
    return;
  }
  if (input.name === target.field && !target.combine?.length) {
    if (value === undefined) {
      delete root[target.field];
    } else {
      root[target.field] = value;
    }
    return;
  }
  if (isUnsupportedCombinedInput(input, inputs, mapping)) return;
  if (target.combine?.length || hasSharedRequestField(inputs, input, mapping)) {
    setCombinedValue(root, inputs, input, value, target, mapping);
    return;
  }
  if (value === undefined) {
    delete root[target.field];
    return;
  }
  root[target.field] = value;
}

export function readWorkflowInputValue(
  object: JsonObject,
  inputs: WorkflowInput[],
  input: WorkflowInput,
  mapping: WorkflowInputMapping = {},
) {
  const target = inputTarget(input, mapping);
  if (!target.field) return undefined;
  const root = requestRoot(object);
  if (target.in === "extension" || target.in === "file+extension") {
    if (target.in === "file+extension" && isFileInput(input, mapping)) {
      return undefined;
    }
    return readExtension(root)[target.field];
  }
  if (input.name === target.field && !target.combine?.length) {
    return root[target.field];
  }
  if (isUnsupportedCombinedInput(input, inputs, mapping)) return undefined;
  if (target.combine?.length || hasSharedRequestField(inputs, input, mapping)) {
    return readCombinedPart(
      root[target.field],
      input.name,
      target.combine ?? sharedParts(inputs, input, mapping),
    );
  }
  return root[target.field];
}

function safeObject(
  json: string,
): { ok: true; value: JsonObject } | { ok: false; error: string } {
  try {
    return { ok: true, value: parseWorkflowInputs(json) };
  } catch (error) {
    return {
      ok: false,
      error: error instanceof Error ? error.message : "Invalid workflow JSON.",
    };
  }
}

function inputTarget(input: WorkflowInput, mapping: WorkflowInputMapping) {
  const mapped = mapping[input.name];
  const applies = String(input.applies ?? "").toLowerCase();
  const location =
    mapped?.in ??
    (input.ignored || input.accepted === false
      ? "none"
      : applies.includes("extension")
        ? "extension"
        : isFileInput(input, mapping)
          ? "file"
          : "body");
  return {
    in: location,
    field: mapped?.field ?? input.request_field ?? input.name,
    combine: mapped?.combine,
  };
}

/** The input's name as a person reads it, for messages. */
function named(input: WorkflowInput) {
  return inputLabel(input, "other");
}

function normalizedType(input: WorkflowInput) {
  return input.type.toLowerCase();
}

/**
 * An input that travels as a multipart file part. Whether it is a picture (or
 * other media) at all is the shared catalog rule (`isMediaInput`: the asset
 * flag, the declared media type, the type), never the input's name; the
 * gateway calls an asset `type: "string"` and flags it `asset: true`. Where it
 * travels is the route's field mapping, else the catalog's "applies" words.
 */
export function isFileInput(
  input: WorkflowInput,
  mapping: WorkflowInputMapping = {},
) {
  const type = normalizedType(input);
  if (FILE_TYPES.has(type)) return true;
  const mapped = mapping[input.name];
  if (mapped?.in === "file" || mapped?.in === "file+extension") return true;
  if (!isMediaInput(input)) return false;
  if (mapped?.in) return false;
  const applies = String(input.applies ?? "").toLowerCase();
  if (applies.includes("file upload") || applies.includes("multipart")) {
    return true;
  }
  if (
    applies.includes("request body") ||
    applies.includes("workflow extension")
  ) {
    return false;
  }
  return type === "asset";
}

/** The multipart part name a file input is sent as. */
export function fileFieldOf(
  input: WorkflowInput,
  mapping: WorkflowInputMapping = {},
): string {
  return inputTarget(input, mapping).field;
}

/**
 * A media input that travels inside the request (a data URI, a link or an
 * asset id) rather than as a multipart file. Whether it is media at all is
 * the shared catalog rule (`isMediaInput`), the same one the Workflows
 * summaries use, never the input's name.
 */
export function isMediaBodyInput(
  input: WorkflowInput,
  mapping: WorkflowInputMapping = {},
): boolean {
  if (input.ignored || input.accepted === false) return false;
  if (isFileInput(input, mapping)) return false;
  const location = inputTarget(input, mapping).in;
  if (location === "none" || location === "file" || location === "form") {
    return false;
  }
  const applies = String(input.applies ?? "").toLowerCase();
  if (applies.includes("file upload") || applies.includes("multipart")) {
    return false;
  }
  return isMediaInput(input);
}

/** Owners only: where an input goes and what it accepts, in the words the old Input details list used. */
function technicalDetail(input: WorkflowInput, mapping: WorkflowInputMapping) {
  return [
    inputExplanation(input, mapping),
    input.applies ? `${input.applies}.` : "",
    input.description ?? "",
  ]
    .map((part) => part.trim())
    .filter(Boolean)
    .join(" ");
}

function inputExplanation(
  input: WorkflowInput,
  mapping: WorkflowInputMapping = {},
) {
  if (isFileInput(input, mapping)) {
    return `Sent as the file part ${fileFieldOf(input, mapping)}.`;
  }
  if (normalizedType(input) === "asset") {
    return "Use a data URI, http(s) URL, gateway asset id, or signed asset URL.";
  }
  if (input.ignored) {
    return "Known input, but this route ignores it for the selected workflow.";
  }
  if (input.accepted === false) {
    return "Known input, but not available for this route.";
  }
  const parts = [`Writes ${input.request_field || input.name}`];
  if (input.default !== undefined)
    parts.push(`default ${valueText(input.default)}`);
  if (input.minimum !== undefined || input.maximum !== undefined) {
    parts.push(`range ${input.minimum ?? "-∞"} to ${input.maximum ?? "∞"}`);
  }
  return `${parts.join(" · ")}.`;
}

function cloneJsonObject(value: JsonObject): JsonObject {
  return JSON.parse(JSON.stringify(value)) as JsonObject;
}

function requestRoot(object: JsonObject): JsonObject {
  if (
    object.request &&
    typeof object.request === "object" &&
    !Array.isArray(object.request)
  ) {
    return object.request as JsonObject;
  }
  return object;
}

function setExtensionValue(root: JsonObject, field: string, value: unknown) {
  const extensions = extensionContainer(root);
  if (value === undefined) {
    delete extensions[field];
  } else {
    extensions[field] = value;
  }
  writeExtensionContainer(root, extensions);
}

function readExtension(root: JsonObject): JsonObject {
  const value = root.extensions;
  if (typeof value === "string") {
    const parsed = parseExtensionString(value);
    return namespaceObject(parsed);
  }
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return namespaceObject(value as JsonObject);
  }
  return {};
}

function extensionEnvelope(root: JsonObject): JsonObject {
  const value = root.extensions;
  if (typeof value === "string") {
    return parseExtensionString(value);
  }
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return value as JsonObject;
  }
  return {};
}

function extensionContainer(root: JsonObject) {
  return namespaceObject(extensionEnvelope(root));
}

function writeExtensionContainer(
  root: JsonObject,
  workflowExtension: JsonObject,
) {
  const envelope = {
    ...extensionEnvelope(root),
    "com.azizam.workflow": workflowExtension,
  };
  root.extensions =
    typeof root.extensions === "string" ? JSON.stringify(envelope) : envelope;
}

function validateExtensionEnvelope(root: JsonObject) {
  const value = root.extensions;
  if (value === undefined || value === null) return;
  const envelope =
    typeof value === "string"
      ? parseExtensionString(value)
      : value && typeof value === "object" && !Array.isArray(value)
        ? (value as JsonObject)
        : null;
  if (!envelope) {
    throw new Error("extensions must be a JSON object.");
  }
  const namespace = envelope["com.azizam.workflow"];
  if (
    namespace !== undefined &&
    namespace !== null &&
    (typeof namespace !== "object" || Array.isArray(namespace))
  ) {
    throw new Error("extensions.com.azizam.workflow must be a JSON object.");
  }
}

function parseExtensionString(value: string): JsonObject {
  let parsed: unknown;
  try {
    parsed = JSON.parse(value);
  } catch {
    throw new Error(
      "extensions must be valid JSON before using guided controls.",
    );
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("extensions must be a JSON object.");
  }
  return parsed as JsonObject;
}

function namespaceObject(value: JsonObject) {
  const namespace = value["com.azizam.workflow"];
  if (namespace && typeof namespace === "object" && !Array.isArray(namespace)) {
    return namespace as JsonObject;
  }
  return {};
}

function setCombinedValue(
  root: JsonObject,
  inputs: WorkflowInput[],
  input: WorkflowInput,
  value: unknown,
  target: { field: string; combine?: string[] },
  mapping: WorkflowInputMapping,
) {
  const parts = target.combine ?? sharedParts(inputs, input, mapping);
  if (target.field === "size" && parts.length >= 2) {
    const current = parseSize(root[target.field]);
    const widthName = parts[0];
    const heightName = parts[1];
    const width =
      input.name === widthName
        ? value
        : (current.width ?? defaultFor(inputs, widthName));
    const height =
      input.name === heightName
        ? value
        : (current.height ?? defaultFor(inputs, heightName));
    if (width === undefined || height === undefined) {
      delete root[target.field];
    } else {
      root[target.field] = `${width}x${height}`;
    }
  }
}

function hasSharedRequestField(
  inputs: WorkflowInput[],
  input: WorkflowInput,
  mapping: WorkflowInputMapping,
) {
  return sharedParts(inputs, input, mapping).length > 1;
}

function isUnsupportedCombinedInput(
  input: WorkflowInput,
  inputs: WorkflowInput[],
  mapping: WorkflowInputMapping,
) {
  if (isFileInput(input, mapping)) return false;
  const target = inputTarget(input, mapping);
  if (input.name === target.field && !target.combine?.length) return false;
  const combined =
    Boolean(target.combine?.length) ||
    hasSharedRequestField(inputs, input, mapping);
  return combined && target.field !== "size";
}

function sharedParts(
  inputs: WorkflowInput[],
  input: WorkflowInput,
  mapping: WorkflowInputMapping,
) {
  const target = inputTarget(input, mapping);
  return inputs
    .filter((item) => inputTarget(item, mapping).field === target.field)
    .filter((item) => item.name !== target.field)
    .map((item) => item.name);
}

function parseSize(value: unknown) {
  if (typeof value !== "string") return {};
  const [width, height] = value.split("x");
  return { width, height };
}

function defaultFor(inputs: WorkflowInput[], name: string) {
  return inputs.find((input) => input.name === name)?.default;
}

function readCombinedPart(value: unknown, name: string, parts: string[]) {
  if (typeof value !== "string") return undefined;
  const { width, height } = parseSize(value);
  const index = parts.indexOf(name);
  if (index === 0) return partNumber(width);
  if (index === 1) return partNumber(height);
  return value;
}

// An omitted side of a saved combined size ("640x") is unset, not zero:
// Number("") is 0, which would show a dimension the stored input never supplied.
function partNumber(part: string | undefined) {
  if (part === undefined || part.trim() === "") return undefined;
  return Number(part);
}

function isUnsupportedValue(value: unknown) {
  return value !== null && typeof value === "object";
}

// The manifest's readable name for one choice; the gateway keys each name by String(value). Only the map's own entries
// count: a choice such as "constructor" must not read a built-in object property as its name.
function choiceName(input: WorkflowInput, option: unknown): string | undefined {
  const labels = input.choice_labels, key = String(option);
  const name = labels && Object.hasOwn(labels, key) ? labels[key] : undefined;
  return typeof name === "string" && name ? name : undefined;
}

/** The name each choice shows: the manifest's own, else the value; two alike also show their values. */
export function enumDisplayNames(input: WorkflowInput, options: readonly unknown[]): string[] {
  const names = options.map(option => choiceName(input, option) ?? String(option));
  const counts = new Map<string, number>();
  for (const name of names) counts.set(name, (counts.get(name) ?? 0) + 1);
  return names.map((name, index) => (counts.get(name) ?? 0) > 1 ? `${name} (${String(options[index])})` : name);
}

// Select IDs live separately from manifest values, which retain their types.
const UNSET = "unset";

function enumOptionId(index: number) {
  return `choice-${index}`;
}

function numberDisplay(value: unknown) {
  return typeof value === "number" && Number.isFinite(value)
    ? String(value)
    : "";
}

function valueText(value: unknown) {
  if (value === undefined) return "none";
  if (typeof value === "string") return value || "empty string";
  return JSON.stringify(value);
}
