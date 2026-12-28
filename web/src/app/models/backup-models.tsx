"use client";

import { useEffect, useRef, useState } from "react";
import { ArrowDown, ArrowUp, X } from "lucide-react";
import { useViewer } from "@/components/shell/session";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { CopyButton } from "@/components/ui/copy-button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { OverflowMenu, OverflowMenuItem, OverflowMenuSeparator } from "@/components/ui/overflow-menu";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { adminFetch } from "@/lib/api";
import { safeModelId } from "@/lib/model-name";
import type { CatalogRow } from "@/lib/product-api";
import { preferredTerms } from "@/lib/terms";
import { levelLabel } from "@/lib/reasoning-levels";
import { choices, decisionModels, effortsFor, errorCopy, isConflict, kinds, listsFrom, nameIssue, newStep, plansPath, pointer, prefix, saveBody, sectionPath, usePath, validPercent, validWait, type BackupList, type BackupUse, type Kind, type Plans, type Section, type Step } from "./backup-models-data";

type Props = { rows: CatalogRow[]; onSaved: () => void | Promise<unknown> };
type Draft = { kind: Kind; name: string; editing: boolean; steps: Step[] };
const kindLabels: Record<Kind, string> = { chat: "Chat", decisions: "Decisions" };
function stepWords({ model, effort, percent, wait }: Step): string {
  const set = [effort && `effort ${levelLabel(effort).toLowerCase()}`, percent && `stops at ${percent}%`, wait && `moves on after ${wait} s`].filter(Boolean);
  return safeModelId(model) + (set.length ? ` (${set.join(", ")})` : "");
}
const order = (list: BackupList) => list.steps.map(stepWords).join(" → ");

function answerWords(use: BackupUse | "failed", name: string): string {
  if (use === "failed") return "Could not load how often each model answered.";
  const row = use.names.find((item) => item.name === name);
  if (!row) return "No answers in the last 7 days.";
  const parts = row.steps.map(({ model, answers }, index) =>
    `${answers.toLocaleString("en-US")} ${index ? "" : answers === 1 ? "answer " : "answers "}from ${safeModelId(model)}`);
  return `Last 7 days: ${parts.join(", ")}`;
}

function price(row: CatalogRow): string {
  if (row.cost.kind === "included") return row.cost.plan_label ? `Included in the ${row.cost.plan_label} subscription` : "Included in a subscription";
  if (row.cost.kind === "paid") {
    const amount = row.cost.price;
    if (typeof amount === "string" && amount.trim()) return amount;
    if (typeof amount === "number" && Number.isFinite(amount)) return `Paid · ${amount}`;
    return "Paid · price not recorded";
  }
  if (row.locality === "local") return preferredTerms.localPricing;
  return row.cost.kind === "free" ? "No provider charge" : "Cost not recorded";
}

export function BackupModels(props: Props) {
  const viewer = useViewer();
  return viewer?.role === "owner" || viewer?.role === "superadmin" ? <OwnerBackupModels {...props} /> : null;
}

function OwnerBackupModels({ rows, onSaved }: Props) {
  const [snapshot, setSnapshot] = useState<Section | null>(null);
  const [use, setUse] = useState<BackupUse | "failed" | null>(null);
  const [plans, setPlans] = useState<Plans | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [search, setSearch] = useState("");
  const [removing, setRemoving] = useState<Pick<BackupList, "kind" | "name"> | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [changed, setChanged] = useState(false);
  const pending = useRef(false);
  const createButton = useRef<HTMLButtonElement>(null);
  const lists = snapshot ? listsFrom(snapshot) : [];
  const models = new Map(rows.map((row) => [row.id, row]));
  const deciders = snapshot ? decisionModels(snapshot, rows) : [];
  const find = ({ kind, name }: Pick<BackupList, "kind" | "name">) => lists.find((list) => list.kind === kind && list.name === name);
  const savedDraft = draft?.editing ? find(draft) : undefined;
  const removingList = removing ? find(removing) : undefined;
  const problem = draft && nameIssue(draft.name, rows, lists, draft.editing);
  const canSave = !!draft && !problem && (!draft.editing || !!savedDraft)
    && draft.steps.length >= (draft.kind === "chat" ? 2 : 1) && draft.steps.length <= 6 && draft.steps.every((step) => validPercent(step.percent) && validWait(step.wait));

  useEffect(() => {
    let active = true;
    adminFetch<Section>(sectionPath).then((value) => { if (active) setSnapshot(value); })
      .catch((failure: unknown) => { if (active) setError(errorCopy(failure, "Could not load backup models.")); });
    adminFetch<BackupUse>(usePath).then((value) => { if (active) setUse(value); }).catch(() => { if (active) setUse("failed"); });
    // Without this list only "Maximum" is missing from the choices.
    adminFetch<Plans>(plansPath).then((value) => { if (active) setPlans(value); }).catch(() => {});
    return () => { active = false; };
  }, []);

  async function read() {
    try {
      setSnapshot(await adminFetch<Section>(sectionPath));
    } catch {
      setSnapshot(null);
      setError((message) => message || "Could not load backup models.");
    }
  }

  function clear() {
    setError(""); setNotice(""); setChanged(false);
  }

  function start(list?: BackupList) {
    clear(); setSearch("");
    setDraft(list ? { kind: list.kind, name: list.name, editing: true, steps: list.steps } : { kind: "chat", name: "", editing: false, steps: [] });
  }

  function updateSteps(steps: Step[]) { setDraft((value) => value && { ...value, steps }); }

  async function write(mode: "save" | "remove") {
    if (pending.current || !snapshot) return;
    const target = mode === "save" ? draft : removing;
    if (!target?.name || (mode === "save" ? !canSave || !draft : !removingList?.removable)) return;
    const { kind, name } = target;
    pending.current = true; setBusy(true); clear();
    try {
      if (mode === "save" && draft) {
        await adminFetch(`${prefix}/changes`, { method: "PATCH", body: saveBody(snapshot.revision, name, draft.steps, kind) });
        setDraft(null);
      } else {
        await adminFetch(`${sectionPath}/entries?${new URLSearchParams({ pointer: pointer(name, kind) })}`, {
          method: "DELETE", headers: { "If-Match": `"${snapshot.revision}"` },
        });
      }
      setNotice(mode === "save" ? `Saved. Apps can now ask for ${name}.` : `Removed ${name}.`);
      await Promise.all([read(), Promise.resolve().then(onSaved).catch(() => {})]);
    } catch (failure) {
      if (isConflict(failure)) {
        setChanged(true);
        setError(mode === "save"
          ? "Someone changed this at the same time. Your list is kept. Check it and save again."
          : "Someone changed this at the same time. Check the current list before removing it.");
        await read();
      } else {
        setError(errorCopy(failure, mode === "save" ? "Could not save the list." : "Could not remove the list."));
      }
      if (mode === "remove") throw failure;
    } finally {
      pending.current = false; setBusy(false);
    }
  }

  let asksLocal = false;
  const destinations = new Set<string>();
  for (const step of draft?.steps ?? []) {
    const row = models.get(step.model);
    if (row?.locality === "local" || (!row && deciders.some((item) => item.id === step.model))) asksLocal = true;
    if (row?.locality === "remote") destinations.add(row.cost.plan_label ?? row.engine_label ?? row.provider ?? "another provider");
  }
  const deciding = draft?.kind === "decisions";
  const needle = search.trim().toLowerCase();
  const options: { id: string; about: string }[] = !draft ? [] : deciding
    ? deciders.filter(({ id, label }) => !draft.steps.some((step) => step.model.toLowerCase() === id.toLowerCase()) && `${id} ${label}`.toLowerCase().includes(needle))
      .map(({ id, label, row }) => ({ id, about: [label, row ? `${row.engine_label ?? row.provider ?? "Provider not specified"} · ${price(row)}` : "On your equipment"].filter(Boolean).join(" · ") }))
    : choices(rows, lists, draft.steps, search).map((row) => ({ id: row.id,
      about: `${row.locality === "local" ? "On your equipment" : row.engine_label ?? row.provider ?? "Provider not specified"} · ${price(row)}` }));
  const kindsShown = kinds.filter((kind) => lists.some((list) => list.kind === kind));

  return <section aria-label="Backup models" className="rounded-panel border-border space-y-3 border p-4">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 className="text-body font-semibold">Backup models</h2>
        <p className="text-meta text-muted-foreground">Give a name to a list of models. When the first cannot answer, the next one does.</p>
      </div>
      <Button ref={createButton} size="sm" variant="secondary" disabled={!snapshot || busy} onClick={() => start()}>Make a list</Button>
    </div>
    {!snapshot && !error && <p role="status" className="text-meta">Loading backup models…</p>}
    {!draft && !removing && error && <p role="alert" className="text-meta">{error}</p>}
    {!snapshot && error && !draft && !removing && <Button size="sm" onClick={() => { setError(""); void read(); }}>Try again</Button>}
    {notice && <p role="status" className="text-meta">{notice}</p>}
    {kindsShown.map((kind) => <div key={kind}>
      {kindsShown.length > 1 && <h3 className="text-meta font-medium">{kindLabels[kind]}</h3>}
      <ul aria-label={`${kindLabels[kind]} lists`} className="divide-border divide-y">{lists.filter((list) => list.kind === kind).map((list) =>
      <li key={list.name} className="flex items-center justify-between gap-3 py-2">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span className="break-all font-mono text-body">{list.name}</span>
            <CopyButton value={list.name} variant="ghost" aria-label={`Copy model name ${list.name}`} />
          </div>
          <p className="break-words text-meta text-muted-foreground">{order(list)}</p>
          {use && kind === "chat" && <p className="break-words text-meta text-muted-foreground">{answerWords(use, list.name)}</p>}
        </div>
        <OverflowMenu label={`Actions for ${list.name}`}>
          <OverflowMenuItem disabled={busy} onSelect={() => start(list)}>Edit</OverflowMenuItem>
          {list.removable && <>
            <OverflowMenuSeparator />
            <OverflowMenuItem danger disabled={busy} onSelect={() => { clear(); setRemoving(list); }}>Remove</OverflowMenuItem>
          </>}
        </OverflowMenu>
      </li>,
      )}</ul>
    </div>)}
    <Dialog open={!!draft} onOpenChange={(open) => { if (!open && !pending.current) setDraft(null); }}>
      {draft && <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-xl" showCloseButton={!busy}
        onCloseAutoFocus={(event) => { event.preventDefault(); createButton.current?.focus(); }}>
        <DialogHeader>
          <DialogTitle>{draft.editing ? "Edit backup models" : "Make a list"}</DialogTitle>
          <DialogDescription>Apps ask for the name you choose. Models are tried in the order below.</DialogDescription>
        </DialogHeader>
        <form className="space-y-4" onSubmit={(event) => { event.preventDefault(); void write("save"); }}>
          <Field label="Name apps will use" error={draft.name ? problem : undefined}>
            <Input value={draft.name} readOnly={draft.editing} disabled={busy} maxLength={64} autoCapitalize="none" spellCheck={false}
              onChange={(event) => setDraft({ ...draft, name: event.target.value })} />
          </Field>
          {!draft.editing && deciders.length > 0 && <div className="space-y-1">
            <p className="text-meta">What it answers</p>
            <Select value={draft.kind} disabled={busy} onValueChange={(kind) => { setSearch(""); setDraft({ ...draft, kind: kind as Kind, steps: [] }); }}>
              <SelectTrigger aria-label="What it answers"><SelectValue /></SelectTrigger>
              <SelectContent>{kinds.map((kind) => <SelectItem key={kind} value={kind}>{kindLabels[kind]}</SelectItem>)}</SelectContent>
            </Select>
            {deciding && <p className="text-meta text-muted-foreground">Quick answers for apps, such as yes or no, or one of a few choices.</p>}
          </div>}
          <fieldset className="space-y-2" disabled={busy}>
            <legend className="mb-2 text-body font-medium">Ask in this order</legend>
            <ol className="space-y-2">{draft.steps.map((step, index) => {
              const row = models.get(step.model);
              const label = safeModelId(step.model);
              const last = index === draft.steps.length - 1;
              const known = deciding ? deciders.find((item) => item.id.toLowerCase() === step.model.toLowerCase()) : row;
              const replace = (next: Partial<Step>) => updateSteps(draft.steps.map((item, at) => at === index ? { ...item, ...next } : item));
              const move = (to: number) => {
                const next = [...draft.steps];
                next.splice(index, 1); next.splice(to, 0, step); updateSteps(next);
              };
              // A saved list may ask one model twice, each time with another effort.
              const turn = draft.steps.slice(0, index).filter((item) => item.model === step.model).length;
              return <li key={`${step.model} ${turn}`} className="rounded-control border-border space-y-2 border p-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="min-w-0 grow text-body">
                    <span className="text-muted-foreground">{index + 1}. </span>
                    <span className="break-all font-mono">{label}</span>
                    {deciding && known && "label" in known && known.label && <span className="text-meta text-muted-foreground"> · {known.label}</span>}
                    {!known && <span className="text-meta text-muted-foreground"> · not available now</span>}
                  </div>
                  <div className="flex items-center gap-1">
                    <Button type="button" size="sm" variant="ghost" disabled={index === 0} aria-label={`Move ${label} up`} onClick={() => move(index - 1)}><ArrowUp aria-hidden size={16} /></Button>
                    <Button type="button" size="sm" variant="ghost" disabled={last} aria-label={`Move ${label} down`} onClick={() => move(index + 1)}><ArrowDown aria-hidden size={16} /></Button>
                    <Button type="button" size="sm" variant="ghost" aria-label={`Remove ${label}`} onClick={() => updateSteps(draft.steps.filter((_, at) => at !== index))}><X aria-hidden size={16} /></Button>
                  </div>
                </div>
                {deciding && row?.cost.kind === "paid" && <p className="text-meta text-muted-foreground">Costs money. As a backup it is asked only for people whose access plan allows paid backups.</p>}
                {(!deciding || !last || !validWait(step.wait)) && <details>
                  <summary className="cursor-pointer text-meta">Options<span className="sr-only"> for {label}</span></summary>
                  <div className="mt-2 grid gap-2 sm:grid-cols-2">
                    {!deciding && <div className="space-y-1">
                      <p className="text-meta">Effort</p>
                      <Select value={step.effort || "app"} disabled={busy} onValueChange={(value) => replace({ effort: value === "app" ? "" : value })}>
                        <SelectTrigger aria-label={`Effort for ${label}`}><SelectValue /></SelectTrigger>
                        <SelectContent>
                          <SelectItem value="app">The app&apos;s choice</SelectItem>
                          {[...new Set([...effortsFor(step.model, plans, row), step.effort])].filter(Boolean).map((option) => <SelectItem key={option} value={option}>{levelLabel(option)}</SelectItem>)}
                        </SelectContent>
                      </Select>
                    </div>}
                    {!deciding && row?.cost.kind === "included" && <Field label="Stop at" help="Skip this model once this much of the subscription is used."
                      error={validPercent(step.percent) ? undefined : "Enter a percent from 1 to 100."}>
                      <Input type="number" min={1} max={100} step="any" placeholder="Percent" value={step.percent} onChange={(event) => replace({ percent: event.target.value })} />
                    </Field>}
                    {/* Nothing follows the last model, so its saved time has no effect there. It is kept for when the order changes. */}
                    {(!last || !validWait(step.wait)) && <Field label="Move on after"
                      help={`Ask the next model if this one has not begun to answer by then. Empty: no limit of its own.${row?.cost.kind === "paid" ? " Its provider may still charge for the request. Until the bill is known, spending limits count the most it can cost, or wait for you if that is not known." : ""}`}
                      error={validWait(step.wait) ? undefined : "Enter 0.1 to 600 seconds."}>
                      <Input type="number" min={0.1} max={600} step="any" placeholder="Seconds" value={step.wait} onChange={(event) => replace({ wait: event.target.value })} />
                    </Field>}
                  </div>
                </details>}
              </li>;
            })}</ol>
            {draft.steps.length === 6 ? <p className="text-meta text-muted-foreground">Six models is the most.</p> : <>
              <Field label="Add a model"><Input type="search" placeholder={deciding ? "Search decision models" : "Search chat models"} value={search} onChange={(event) => setSearch(event.target.value)} /></Field>
              {options.length ? <ul aria-label={deciding ? "Decision models" : "Chat models"} className="max-h-40 space-y-1 overflow-y-auto">
                {options.map(({ id, about }) => <li key={id}>
                  <Button type="button" size="sm" variant="ghost" className="h-auto w-full flex-col items-start whitespace-normal py-1.5 text-left"
                    aria-label={`Add ${id}`} onClick={() => {
                      updateSteps([...draft.steps, newStep(id)]); setSearch("");
                    }}>
                    <span className="break-all font-mono">{id}</span>
                    <span className="text-meta text-muted-foreground">{about}</span>
                  </Button>
                </li>)}
              </ul> : <p className="text-meta text-muted-foreground">{deciding ? "No other decision models." : "No matching chat models."}</p>}
            </>}
          </fieldset>
          {asksLocal && destinations.size > 0 && <p className="text-meta text-muted-foreground">When this list asks a model that is not on your equipment, the {deciding ? "question" : "conversation"} goes to {Array.from(destinations).join(" or ")}.</p>}
          {error && <p role="alert" className="text-meta">{error}</p>}
          {changed && savedDraft && <p className="text-meta">Saved now: {order(savedDraft)}</p>}
          {draft.editing && snapshot && !savedDraft && <p className="text-meta">This name is no longer saved. Your draft is still here.</p>}
          {!snapshot && <Button type="button" size="sm" disabled={busy} onClick={() => void read()}>Read current lists</Button>}
          <DialogFooter>
            <Button type="button" variant="ghost" disabled={busy} onClick={() => setDraft(null)}>Cancel</Button>
            <Button type="submit" disabled={!snapshot || !canSave || busy}>Save</Button>
          </DialogFooter>
        </form>
      </DialogContent>}
    </Dialog>
    <ConfirmDialog open={!!removing} onOpenChange={(open) => { if (!open) { setRemoving(null); setError(""); } }}
      title={`Remove ${removing?.name ?? ""}?`} confirmLabel="Remove" confirmDisabled={!removingList?.removable}
      fallbackFocus={() => [createButton.current]}
      description={<>
        Apps that ask for it will get an error.
        {error && <span role="alert" className="mt-2 block">{error}</span>}
        {changed && removingList && <span className="mt-2 block">Saved now: {order(removingList)}</span>}
        {!snapshot && <Button type="button" size="sm" onClick={() => void read()}>Read current lists</Button>}
      </>}
      onConfirm={() => write("remove")} />
  </section>;
}
