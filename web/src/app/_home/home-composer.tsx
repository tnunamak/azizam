"use client";

import Link from "next/link";
import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type ClipboardEvent,
  type DragEvent,
  type FormEvent,
  type KeyboardEvent,
  type ReactNode,
  type RefObject,
} from "react";
import { useQuery } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { ArrowUp, ChevronDown } from "lucide-react";
import { cn } from "@/lib/cn";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Segmented, type SegmentOption } from "@/components/product/segmented";
import { capabilityMeta } from "@/components/product/readiness";
import { productApi, type ModelsCatalog } from "@/lib/product-api";
import { modelDisplayName, prettifyModelId } from "@/lib/model-name";
import type { CapabilityStateKey, CapabilityView } from "@/lib/capability-state";
import { FILE_MISSING_NOTE } from "@/lib/workflow-availability";
import type { HomeCapability } from "./home-api";
import { rememberMade, storeHomeHandoff } from "./handoff";
import { homeMediaLimitNotice } from "./presentation";
import { AttachFileButton, HomeMediaInput, PickedFileChip, SlotControl, type PasteTakers, type PickedFrom } from "./home-media-input";
import {
  capabilityIs,
  capabilityLabel,
  composerInputs,
  mediaPhrase,
  mediaInputKey,
  joinNames,
  fitsMediaInput,
  kindOf,
  actionLabel,
  isRecordable,
  promptPlaceholder,
  runFacts,
  tryHasOwnTab,
  wordsToMediaRow,
} from "./home-model";

/** The states a person can still make something in. Off, down and blocked cannot run. */
const USABLE = new Set(["ready", "busy", "degraded", "unknown"]);
const CHOOSER_SHOWN = 5;

type CatalogRow = ModelsCatalog["models"][number];

/** A catalog row's facts, in the shape a capability row carries, so one line reads both. */
function factsFromCatalog(row: CatalogRow, base: HomeCapability): HomeCapability {
  const price = row.cost?.price;
  return {
    ...base,
    typical_seconds: row.timing?.typical_seconds ?? null,
    cost_hint: {
      // A subscription model has no per-token price: Home makes no claim about its cost.
      kind: row.cost?.kind === "free" || row.cost?.kind === "paid" ? row.cost.kind : "unknown",
      price_usd: typeof price === "number" ? price : null,
    },
  };
}

/** The message above the composer when the chosen capability cannot run: one fact, one next step. */
function stateNotice(
  row: HomeCapability,
  view: CapabilityView | undefined,
  owner: boolean,
  ownerName: string | null,
): { text: string; action: { label: string; href: string } | null } | null {
  if (!view || USABLE.has(view.state)) return null;
  if (row.reason_code === "required_file_missing") {
    return {
      text: owner ? FILE_MISSING_NOTE : view.detail ?? FILE_MISSING_NOTE,
      action: owner ? { label: "Open Engines", href: "/engines/" } : null,
    };
  }
  const label = capabilityLabel(row);
  const who = ownerName ?? "the gateway owner";
  if (view.held)
    return {
      // The gateway's sentence says what is paused, until when and why.
      text: view.detail ?? `${capabilityIs(label, "off for now")}.`,
      action: owner ? { label: "Open Engines", href: "/engines/" } : null,
    };
  if (owner) {
    if (view.state === "blocked")
      return { text: `${capabilityIs(label, "not in your access plan")}.`, action: { label: "Open People", href: "/people?tab=plans" } };
    return {
      text: `${capabilityIs(label, view.word.toLowerCase())}. ${view.detail ?? "Check it in Engines."}`,
      action: { label: "Open Engines", href: "/engines/" },
    };
  }
  if (view.state === "blocked")
    return { text: `${capabilityIs(label, "not in your access plan")}. Ask ${who} to change it.`, action: null };
  if (view.state === "down")
    return { text: `${capabilityIs(label, "down")}. Ask ${who} to look at it.`, action: null };
  return { text: `${capabilityIs(label, "turned off")}. Ask ${who} to turn it back on.`, action: null };
}

/** Whether a row scrolls sideways and has more out of view on its right; the edge fade shows only then. */
function useMoreToRight(ref: RefObject<HTMLElement | null>, count: number): boolean {
  const [more, setMore] = useState(false);
  useEffect(() => {
    const row = ref.current;
    if (!row) return;
    const check = () => setMore(row.scrollWidth - row.clientWidth - row.scrollLeft > 1);
    check();
    row.addEventListener("scroll", check, { passive: true });
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(check);
    observer?.observe(row);
    return () => {
      row.removeEventListener("scroll", check);
      observer?.disconnect();
    };
  }, [ref, count]);
  return more;
}

/**
 * A capability that is not working: a small dot after its name, and its word for screen readers. Choosing
 * it explains the fault in the composer. The owner sees no dot: the gateway panel (or, below 1024 px, its
 * one-row banner) is the one place the fault shows for them.
 */
function StateNote({ state, word, ownerQuiet }: { state: CapabilityStateKey; word: string; ownerQuiet: boolean }) {
  return (
    // Relative, so the word for screen readers stays inside the chooser's scroll box and never widens the page.
    <span className="relative inline-flex items-center">
      {ownerQuiet ? null : (
        <span
          aria-hidden="true"
          className={cn("size-1.5 shrink-0 rounded-full", state === "down" ? "bg-destructive" : "bg-muted-foreground/60")}
        />
      )}
      <span className="sr-only">{word}</span>
    </span>
  );
}

/** The row the composer works with: the one chosen, else the first that can run now, else the first. */
export function selectedRow(rows: HomeCapability[], views: CapabilityView[], chosen: string | null): HomeCapability | null {
  const viewByKind = new Map(views.map((view) => [view.key, view]));
  const usableRow = rows.find((row) => USABLE.has(viewByKind.get(kindOf(row))?.state ?? "ready"));
  return rows.find((row) => kindOf(row) === chosen) ?? usableRow ?? rows[0] ?? null;
}

export function ChooserSkeleton() {
  return (
    <div role="status" aria-label="Loading what you can make" aria-busy="true" className="flex min-w-0 gap-2 overflow-hidden sm:justify-center">
      {[0, 1, 2, 3, 4].map((item) => (
        <Skeleton key={item} className="h-8 w-23 shrink-0 rounded-full motion-reduce:animate-none max-sm:h-11" />
      ))}
    </div>
  );
}

/**
 * The chooser and the composer. Every option, model name, cost and wait comes from the rows
 * `/me/api/home` returned, plus the catalog when the model picker opens (or a non-default model is
 * chosen). Make hands the work to Try: a prompt travels in sessionStorage, never in the URL.
 */
export function HomeComposer({
  rows,
  views,
  loading,
  owner,
  ownerName,
  paidOff,
  kind: chosenKind,
  onKindChange,
  chooser = true,
}: {
  rows: HomeCapability[];
  views: CapabilityView[];
  loading: boolean;
  owner: boolean;
  ownerName: string | null;
  /** The spend cap is reached: paid models cannot run, and free ones still can. */
  paidOff: boolean;
  /** The kind of work chosen (the page owns the choice, so a list row can choose it too). */
  kind: string | null;
  onKindChange: (kind: string) => void;
  /** Whether the chips under the box show. A first visit's cards are the chooser instead. */
  chooser?: boolean;
}) {
  const router = useRouter();
  const waitingForId = useId();
  const viewByKind = new Map(views.map((view) => [view.key, view]));
  const selected = selectedRow(rows, views, chosenKind);
  const kind = selected ? kindOf(selected) : "";
  const recommended = selected?.use_name ?? selected?.recommended_model ?? selected?.title ?? null;
  const pickerNames = selected
    ? [...new Set([recommended, ...(selected.use_names ?? [])].filter((name): name is string => Boolean(name)))]
    : [];
  const [modelChoice, setModelChoice] = useState<Record<string, string>>({});
  const remembered = kind && modelChoice[kind];
  const model = remembered && pickerNames.includes(remembered) ? remembered : recommended;
  const [prompt, setPrompt] = useState("");
  const [pickerOpen, setPickerOpen] = useState(false);
  const usesCatalog = pickerOpen || (model !== null && model !== recommended);
  const { data: catalogData } = useQuery({
    queryKey: ["home", "model-catalog"],
    queryFn: () => productApi.models(),
    enabled: usesCatalog && !loading,
    staleTime: 60_000,
  });
  const catalogRows: CatalogRow[] = [...(catalogData?.models ?? []), ...(catalogData?.aliases ?? [])];
  const catalogRowFor = (name: string | null) =>
    name ? catalogRows.find((row) => row.id === name || row.use_names?.includes(name)) ?? null : null;


  const view = viewByKind.get(kind);
  const notice = selected ? stateNotice(selected, view, owner, ownerName) : null;
  const facts = (() => {
    if (!selected || !model) return null;
    if (model === recommended) return selected;
    const entry = catalogRowFor(model);
    return entry ? factsFromCatalog(entry, selected) : null;
  })();
  const factsLine = facts ? runFacts(facts) : "";
  const cost = facts?.cost_hint?.kind;
  const runnable = !loading && selected !== null && USABLE.has(view?.state ?? "ready") && !(paidOff && cost === "paid");
  const verb = actionLabel(selected);
  // What the chosen capability asks for comes from its declarations: text and each named media slot. Files are kept per kind of work, so choosing another kind and back keeps them.
  const inputs = composerInputs(selected);
  const [files, setFiles] = useState<Record<string, File | null>>({});
  const fileFor = (slot: string) => files[`${kind}:${slot}`] ?? null;
  // What the Library called a file picked from it; it names the chip only while that is still the file held.
  const [fromLibrary, setFromLibrary] = useState<Record<string, { file: File; title: string }>>({});
  const titleFor = (slot: string) => {
    const entry = fromLibrary[`${kind}:${slot}`];
    return entry && entry.file === fileFor(slot) ? entry.title : null;
  };
  /** A file chosen by the input's own controls (the dialog, a drop, the Library), with what the Library called it. */
  const chooseFile = (slot: string) => (file: File | null, from?: PickedFrom) => {
    const key = `${kind}:${slot}`;
    setFiles((current) => ({ ...current, [key]: file }));
    setFromLibrary((current) => {
      const next = { ...current };
      if (file && from?.title) next[key] = { file, title: from.title };
      else delete next[key];
      return next;
    });
  };
  // Each file input registers its paste taker and focus target by slot, not by media kind.
  const takers = useRef<PasteTakers["current"]>({});
  const attachButtons = useRef<Record<string, HTMLButtonElement | null>>({});
  // Each slot owns a stable portal destination, in declaration order, including while it is empty.
  const [chipHosts, setChipHosts] = useState<Record<string, HTMLDivElement | null>>({});
  const registerChipHost = useCallback((slot: string, node: HTMLDivElement | null) => {
    setChipHosts((current) => current[slot] === node ? current : { ...current, [slot]: node });
  }, []);
  const missingInputs = inputs.media.filter((input) => !fileFor(mediaInputKey(input)));
  const missingInput = missingInputs[0] ?? null;
  // A Library pick is still arriving for one of the inputs: Make waits, as it would for a missing file.
  const [arriving, setArriving] = useState<Record<string, boolean>>({});
  const pickArriving = inputs.media.some((input) => arriving[`${kind}:${mediaInputKey(input)}`]);
  const arrivingFor = (input: (typeof inputs.media)[number]) => (pending: boolean) =>
    setArriving((current) =>
      current[`${kind}:${mediaInputKey(input)}`] === pending ? current : { ...current, [`${kind}:${mediaInputKey(input)}`]: pending },
    );
  // When words are the main input and a file is the second thing it takes (an edit), the file is a chip above the
  // words with an attach button in the toolbar. The large drop zone is for a capability whose inputs have no words.
  const multipleFiles = inputs.media.length > 1;
  const filesBesideWords = multipleFiles || (inputs.text === "required" && inputs.media.length > 0);
  const textReady = inputs.text !== "required" || prompt.trim().length > 0;
  const mediaLimitNotice = homeMediaLimitNotice(selected?.required_media_inputs?.length, inputs.media.length);
  const canMake = runnable && missingInput === null && !pickArriving && textReady && model !== null;
  // Why Make waits, naming each missing slot in declaration order.
  const waitingFor = missingInput ? `Add ${joinNames(missingInputs.map(mediaPhrase))} to start` : !textReady ? "Write what you want to start" : pickArriving ? "Wait for the chosen file" : model === null ? "No model name is available yet" : null;
  // A capability that needs a picture can start from words: they become a picture first, in Try, when a capability
  // that makes pictures from words is usable. The offer shows only while the words are typed and no picture is chosen.
  const needsImage = inputs.media.some((input) => input.modality === "image");
  const pictureRow = needsImage ? wordsToMediaRow(rows, "image") : null;
  const pictureKind = pictureRow ? kindOf(pictureRow) : null;
  const pictureModel = pictureRow ? (pictureRow.use_name ?? pictureRow.recommended_model ?? pictureRow.title ?? null) : null;
  const pictureReady =
    pictureRow !== null &&
    pictureModel !== null &&
    USABLE.has(viewByKind.get(pictureKind ?? "")?.state ?? "ready") &&
    !(paidOff && pictureRow.cost_hint?.kind === "paid");
  const offerPictureFirst =
    inputs.text !== "none" && missingInputs.some((input) => input.modality === "image") && pictureReady && prompt.trim().length > 0;

  const options: SegmentOption<string>[] = rows.map((row) => {
    const state = viewByKind.get(kindOf(row));
    return {
      value: kindOf(row),
      label: capabilityLabel(row),
      icon: capabilityMeta(kindOf(row), row.output_modalities).icon,
      badge: state && !USABLE.has(state.state) ? <StateNote state={state.state} word={state.word} ownerQuiet={owner} /> : null,
    };
  });
  const shown = options.slice(0, CHOOSER_SHOWN);
  const more = options.slice(CHOOSER_SHOWN);
  const chooserRef = useRef<HTMLDivElement>(null);
  const moreToRight = useMoreToRight(chooserRef, shown.length);

  function pushToTry(handoffKind: string, handoffModel: string, workflow: string | null) {
    const params = new URLSearchParams({ capability: handoffKind, model: handoffModel });
    // Try runs a kind without a tab of its own through its workflow, so the chosen workflow must travel too.
    if (workflow && !tryHasOwnTab(handoffKind)) params.set("workflow", workflow);
    router.push(`/try/?${params.toString()}`);
  }

  function startWork(event?: FormEvent) {
    event?.preventDefault();
    if (!canMake || !model || !selected) return;
    const text = inputs.text === "none" ? "" : prompt.trim();
    const chosen = inputs.media.map((input) => fileFor(mediaInputKey(input))).filter((file): file is File => file !== null);
    storeHomeHandoff({ capability: kind, model, prompt: text, files: chosen, file_inputs: inputs.media.map(mediaInputKey) });
    if (text) rememberMade({ capability: kind, prompt: text });
    pushToTry(kind, model, model === recommended ? (selected.workflow ?? null) : (catalogRowFor(model)?.workflow ?? null));
  }

  /** Opens Try on this kind of work with no file, for what Home cannot take (a recording made on the spot). */
  function openInTry() {
    if (!runnable || !model || !selected) return;
    storeHomeHandoff({ capability: kind, model, prompt: "" });
    pushToTry(kind, model, model === recommended ? (selected.workflow ?? null) : (catalogRowFor(model)?.workflow ?? null));
  }

  // A drop or paste fills empty slots whose declared filters fit, without using a file twice. Each picker keeps
  // type checks and cancellation of an arriving Library pick identical to a dialog selection.
  function takeFiles(candidates: File[]): boolean {
    if (!candidates.length || !runnable) return false;
    const remaining = [...candidates];
    let tookFile = false;
    for (const input of inputs.media) {
      const slot = mediaInputKey(input);
      const take = takers.current[slot];
      if (fileFor(slot) || !take) continue;
      const match = remaining.findIndex((file) => fitsMediaInput(file, input));
      if (match === -1) continue;
      const [file] = remaining.splice(match, 1);
      take(file);
      tookFile = true;
    }
    if (tookFile) return true;
    // A wrong-type file gets the existing picker's alert, even when all slots are full.
    // Compatible files never replace an already filled slot merely because they were pasted.
    const wrong = candidates.find((file) => !inputs.media.some((input) => fitsMediaInput(file, input)));
    const target = missingInput ?? inputs.media[0];
    if (wrong && target) {
      takers.current[mediaInputKey(target)]?.(wrong);
      return true;
    }
    return false;
  }

  function onPaste(event: ClipboardEvent<HTMLDivElement>) {
    if (takeFiles(Array.from(event.clipboardData.files))) event.preventDefault();
  }

  function onDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    takeFiles(Array.from(event.dataTransfer.files));
  }

  function makePictureFirst() {
    const text = prompt.trim();
    if (!pictureReady || !pictureRow || !pictureKind || !pictureModel || !text) return;
    storeHomeHandoff({ capability: pictureKind, model: pictureModel, prompt: text });
    rememberMade({ capability: pictureKind, prompt: text });
    pushToTry(pictureKind, pictureModel, pictureRow.workflow ?? null);
  }

  // Enter makes; Shift+Enter starts a new line. A key still being composed (an IME's) is left alone. Safari sends
  // the Enter that confirms an IME candidate after compositionend, with isComposing false and keyCode 229.
  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
    event.preventDefault();
    startWork();
  }

  const nameOf = (name: string) => {
    if (selected && name === recommended && selected.title) return selected.title;
    const entry = catalogRowFor(name);
    return entry ? modelDisplayName(name, { models: [entry], aliases: [] }) : prettifyModelId(name);
  };
  const placeholder =
    inputs.media.length === 0 ? promptPlaceholder(selected) : inputs.text === "optional" ? "Add a note (optional)" : promptPlaceholder(selected);

  const chips = loading || !selected ? (
    <ChooserSkeleton />
  ) : (
    // On a phone the row bleeds to the screen's edges, so a chip is cut by the screen, never by the page's
    // padding, and it scrolls chip by chip; the fade on its trailing edge says there is more.
    <div className="flex min-w-0 items-center gap-2 max-sm:-mx-(--page-pad) sm:justify-center">
      <div className="relative flex min-w-0">
        <Segmented<string>
          ref={chooserRef}
          label="What to make"
          value={kind}
          options={shown}
          onChange={onKindChange}
          scroll
          pill
          className="max-sm:scroll-px-(--page-pad) max-sm:px-(--page-pad)"
        />
        {moreToRight ? (
          <span
            aria-hidden="true"
            data-slot="chooser-fade"
            className="from-background pointer-events-none absolute inset-y-0 right-0 w-6 bg-linear-to-l to-transparent"
          />
        ) : null}
      </div>
      {more.length ? (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <button type="button" className={cn(CHIP, "text-muted-foreground")}>
              More
              <ChevronDown aria-hidden="true" className="size-4" />
            </button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="start">
            <DropdownMenuRadioGroup value={kind} onValueChange={onKindChange}>
              {more.map((option) => (
                <DropdownMenuRadioItem key={option.value} value={option.value}>
                  {option.label}
                  {option.badge}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
          </DropdownMenuContent>
        </DropdownMenu>
      ) : null}
    </div>
  );

  return (
    <div className="mx-auto w-full max-w-(--content-composer) min-w-0 space-y-3">
      <ComposerFrame onPaste={onPaste} onDrop={onDrop}>
        {notice ? (
          <p role="status" className="text-meta flex flex-wrap items-center gap-x-3 gap-y-2 px-5 pt-4">
            <span>{notice.text}</span>
            {notice.action ? (
              <Link
                prefetch={false}
                href={notice.action.href}
                className="text-link inline-flex items-center font-medium underline-offset-4 hover:underline max-sm:min-h-11"
              >
                {notice.action.label}
              </Link>
            ) : null}
          </p>
        ) : null}
        {multipleFiles ? (
          <div className="flex flex-col">
            {inputs.media.map((input) => (
              <SlotChipHost
                key={`${kind}:${mediaInputKey(input)}`}
                slot={`${kind}:${mediaInputKey(input)}`}
                onHost={registerChipHost}
              />
            ))}
          </div>
        ) : filesBesideWords
          ? inputs.media.map((input) => {
              const picked = fileFor(mediaInputKey(input));
              return picked ? (
                <PickedFileChip
                  key={`${kind}:${mediaInputKey(input)}`}
                  input={input}
                  file={picked}
                  title={titleFor(mediaInputKey(input))}
                  onRemove={() => {
                    chooseFile(mediaInputKey(input))(null);
                    // The chip is gone; focus goes to the attach button, the way to choose again.
                    attachButtons.current[mediaInputKey(input)]?.focus();
                  }}
                />
              ) : null;
            })
          : inputs.media.map((input) => (
          <HomeMediaInput
            key={`${kind}:${mediaInputKey(input)}`}
            input={input}
            file={fileFor(mediaInputKey(input))}
            onFile={chooseFile(mediaInputKey(input))}
            disabled={!runnable}
            onPendingChange={arrivingFor(input)}
            takers={takers}
          >
            {isRecordable(selected, input.modality) ? (
              <button
                type="button"
                onClick={openInTry}
                disabled={!runnable}
                className="text-link text-meta inline-flex items-center font-medium underline-offset-4 hover:underline max-sm:min-h-11"
              >
                Or record in Try
              </button>
            ) : null}
          </HomeMediaInput>
        ))}
        {inputs.text !== "none" ? (
          <>
            <label htmlFor="home-prompt" className="sr-only">
              {placeholder}
            </label>
            {/* One box for the whole page: it keeps what was typed while the list loads. */}
            <Textarea
              id="home-prompt"
              rows={inputs.media.length ? 2 : 3}
              placeholder={placeholder}
              value={prompt}
              onChange={(event) => setPrompt(event.target.value)}
              onKeyDown={onKeyDown}
              className={cn(
                // The card shows the focus edge; the box adds none of its own, so nothing overlaps the card's border.
                "text-heading placeholder:text-muted-foreground resize-none border-0 bg-transparent px-(--composer-pad) pt-4 pb-1 font-normal shadow-none focus-visible:border-transparent! focus-visible:ring-0!",
                inputs.media.length ? "min-h-16" : "min-h-24 sm:min-h-26",
              )}
            />
          </>
        ) : null}
        {offerPictureFirst ? (
          <div className="text-meta text-muted-foreground flex flex-wrap items-center gap-x-3 gap-y-2 px-5 pb-3">
            <button
              type="button"
              className="text-link inline-flex items-center font-medium underline-offset-4 hover:underline max-sm:min-h-11"
              onClick={makePictureFirst}
            >
              Make a picture of this first
            </button>
          </div>
        ) : null}
        <form onSubmit={startWork} className={cn("flex gap-2 px-3 pb-3", multipleFiles ? "items-end max-sm:flex-wrap" : "items-center")}>
          {/* The model and what a run costs read as one group; on a phone the facts sit under the model. */}
          <div className={cn("flex min-w-0 flex-1 flex-col items-start gap-1", multipleFiles ? "max-sm:basis-full" : "sm:flex-row sm:items-center sm:gap-3")}>
            {/* The attach button and the model chip share a line, so a phone does not give the button a row of its own. */}
            <div className={cn("flex max-w-full min-w-0 items-center gap-2 max-sm:flex-wrap", multipleFiles ? "flex-wrap max-sm:w-full" : "sm:max-w-[60%]")}>
            {multipleFiles
              ? inputs.media.map((input) => (
                  <SlotControl
                    key={`${kind}:${mediaInputKey(input)}`}
                    input={input}
                    title={titleFor(mediaInputKey(input))}
                    file={fileFor(mediaInputKey(input))}
                    onFile={chooseFile(mediaInputKey(input))}
                    disabled={!runnable}
                    onPendingChange={arrivingFor(input)}
                    takers={takers}
                    chipHost={chipHosts[`${kind}:${mediaInputKey(input)}`] ?? null}
                    buttonRef={(node) => {
                      attachButtons.current[mediaInputKey(input)] = node;
                    }}
                  />
                ))
              : filesBesideWords
              ? inputs.media.map((input) => (
                  <AttachFileButton
                    key={`${kind}:${mediaInputKey(input)}`}
                    input={input}
                    file={fileFor(mediaInputKey(input))}
                    onFile={chooseFile(mediaInputKey(input))}
                    disabled={!runnable}
                    onPendingChange={arrivingFor(input)}
                    takers={takers}
                    buttonRef={(node) => {
                      attachButtons.current[mediaInputKey(input)] = node;
                    }}
                  />
                ))
              : null}
            {selected ? (
              <DropdownMenu onOpenChange={setPickerOpen}>
                <DropdownMenuTrigger asChild>
                  <button type="button" className={cn(CHIP, "bg-muted hover:bg-accent max-w-full min-w-0 border-transparent")}>
                    <span className="truncate">{model ? nameOf(model) : ""}</span>
                    <ChevronDown aria-hidden="true" className="text-muted-foreground size-4 shrink-0" />
                  </button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start" className="max-h-80 overflow-y-auto">
                  <DropdownMenuRadioGroup
                    value={model ?? ""}
                    onValueChange={(value) => setModelChoice((current) => ({ ...current, [kind]: value }))}
                  >
                    {pickerNames.map((name) => (
                      <DropdownMenuRadioItem key={name} value={name}>
                        {nameOf(name)}
                      </DropdownMenuRadioItem>
                    ))}
                  </DropdownMenuRadioGroup>
                </DropdownMenuContent>
              </DropdownMenu>
            ) : (
              <Skeleton className="h-8 w-28 rounded-full motion-reduce:animate-none" />
            )}
            </div>
            {runnable && waitingFor ? (
              <p id={waitingForId} className="text-muted-foreground text-meta min-w-0 max-w-full break-words text-pretty max-sm:px-1">{waitingFor}</p>
            ) : null}
            {runnable && mediaLimitNotice ? (
              <p className="text-muted-foreground text-meta min-w-0 max-w-full break-words text-pretty max-sm:px-1">{mediaLimitNotice}</p>
            ) : null}
            {factsLine && !(runnable && (mediaLimitNotice || missingInput)) ? (
              <p className="text-muted-foreground text-meta min-w-0 max-w-full break-words text-pretty max-sm:px-1">{factsLine}</p>
            ) : null}
          </div>
          <button
            type="submit"
            data-slot="button"
            data-variant="default"
            aria-disabled={!canMake}
            aria-describedby={runnable && waitingFor ? waitingForId : undefined}
            title={!canMake && runnable ? (waitingFor ?? undefined) : undefined}
            onClick={(event) => {
              if (!canMake) event.preventDefault();
            }}
            className={cn(MAKE, canMake ? MAKE_READY : MAKE_RESTING, multipleFiles && "max-sm:ml-auto")}
          >
            {verb}
            <ArrowUp aria-hidden="true" className="size-4" />
          </button>
        </form>
      </ComposerFrame>
      {chooser ? chips : null}
    </div>
  );
}

/** Stable host refs avoid detaching a chip on each file or prompt update. */
function SlotChipHost({ slot, onHost }: {
  slot: string;
  onHost: (slot: string, node: HTMLDivElement | null) => void;
}) {
  const ref = useCallback((node: HTMLDivElement | null) => onHost(slot, node), [slot, onHost]);
  return <div ref={ref} />;
}

/** A pill in the composer's world: the model chip, the chooser's More and (in Segmented) the chooser. */
const CHIP =
  "border-border text-foreground text-meta hover:bg-muted inline-flex h-8 shrink-0 items-center gap-1.5 rounded-full border px-3 font-medium whitespace-nowrap transition-colors duration-(--motion-fast) max-sm:min-h-11";

/**
 * Make is always findable and says what it will do. While a required input is missing it reads as unavailable
 * (muted, not-allowed cursor, aria-disabled so it stays focusable and says why on hover and in the line beside
 * it), then takes the action colour once there is something to make.
 */
const MAKE =
  "focus-visible:ring-ring inline-flex h-10 shrink-0 items-center justify-center gap-1.5 rounded-full px-4 text-meta font-semibold whitespace-nowrap transition-colors duration-(--motion-fast) focus-visible:ring-2 focus-visible:ring-offset-2 focus-visible:outline-none max-sm:min-h-11 xl:h-9";
const MAKE_RESTING = "bg-muted text-muted-foreground cursor-not-allowed";
const MAKE_READY = "bg-make text-make-foreground hover:bg-make/90 cursor-pointer";

/**
 * The page's one lifted object (DESIGN "Composer"). Light: a hairline and a soft shadow, the 3:1 control
 * edge on hover. Dark: a surface 5% lighter than the page, with no edge. Both show the focus colour while
 * someone is typing in it.
 */
function ComposerFrame({
  children, onPaste, onDrop,
}: {
  children: ReactNode;
  onPaste?: (event: ClipboardEvent<HTMLDivElement>) => void;
  onDrop?: (event: DragEvent<HTMLDivElement>) => void;
}) {
  return (
    <div
      data-slot="composer"
      onPaste={onPaste}
      onDrop={onDrop}
      onDragOver={(event) => event.preventDefault()}
      className="bg-composer border-composer-edge hover:border-composer-edge-hover focus-within:border-ring! rounded-composer shadow-composer w-full min-w-0 border transition-colors duration-(--motion-fast)"
    >
      {children}
    </div>
  );
}
