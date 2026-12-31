"use client";

import { useId, useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";

import type { Service } from "@/lib/api";
import {
  isConflict,
  modeError,
  modesApi,
  useEngineModes,
  useTakeModes,
  type EngineMode,
  type EngineModes,
  type RunningMode,
} from "@/lib/engine-modes";
import { ListCard, ListRow } from "@/components/product/list-card";
import { RunningModePanel } from "@/components/product/running-mode";
import { useViewer } from "@/components/shell/session";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  OverflowMenu,
  OverflowMenuItem,
  OverflowMenuSeparator,
} from "@/components/ui/overflow-menu";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import { toast } from "@/lib/toast";
import { humanCapabilities } from "./engine-groups";

type Draft = { id: string | null; name: string; reason: string; engines: string[]; revision: string };
type ModeSelection = { mode: EngineMode; revision: string };

function sameSchedule(mode: EngineMode | RunningMode, { modes, running }: EngineModes) {
  if (!modes.some((item) => item.id === mode.id)) return false;
  if (!("started_at" in mode)) return running?.id !== mode.id;
  return running?.id === mode.id && !!mode.run_id && running.run_id === mode.run_id &&
    running.ends_at === mode.ends_at && running.switch_back === mode.switch_back;
}

function joined(names: string[]): string {
  if (names.length < 3) return names.join(" and ");
  return `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
}

/**
 * Modes on the Engines page: one button keeps a set of engines out of use, one
 * button goes back to normal. An admin sees them; only the owner changes them.
 */
export function Modes({
  engines,
  engineName,
}: {
  /** The engines a mode can keep off, as this page lists them. */
  engines: Service[];
  engineName: (id: string) => string;
}) {
  const viewer = useViewer();
  const owner = viewer.role === "owner" || viewer.role === "superadmin";
  const { data, isError, refetch } = useEngineModes();
  const take = useTakeModes();
  const makeButton = useRef<HTMLButtonElement | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [ending, setEnding] = useState<{ mode: EngineMode | RunningMode; revision: string } | null>(null);
  const [deleting, setDeleting] = useState<ModeSelection | null>(null);

  const changedMeanwhile = async (schedule?: EngineMode | RunningMode) => {
    const fresh = await refetch();
    if (schedule) {
      if (!fresh.isSuccess) return;
      if (sameSchedule(schedule, fresh.data)) {
        setEnding({ mode: schedule, revision: fresh.data.revision });
        return;
      }
    }
    setEnding(null);
    setDeleting(null);
    toast.error("The modes changed meanwhile", { description: "Nothing was saved. Look at them again." });
  };
  const start = useMutation({
    mutationFn: ({ mode, revision }: ModeSelection) => modesApi.start(mode.id, revision),
    onSuccess: take,
    onError: (error) => {
      if (isConflict(error)) return changedMeanwhile();
      toast.error("The mode could not be turned on", {
        description: modeError(error, "Nothing was changed. Try again."),
      });
    },
  });
  const normal = useMutation({
    mutationFn: modesApi.normal,
    onSuccess: (next) => {
      take(next);
      toast.success("Back to normal", { description: "Engines start again when someone needs them." });
    },
    onError: (error) => {
      if (isConflict(error)) return changedMeanwhile();
      toast.error("Could not go back to normal", {
        description: modeError(error, "The mode is still on. Try again."),
      });
    },
  });
  const remove = useMutation({
    mutationFn: ({ mode, revision }: ModeSelection) => modesApi.remove(mode.id, revision),
    onSuccess: (next) => {
      take(next);
      toast.success("Mode deleted");
    },
    onError: (error) => {
      if (isConflict(error)) return changedMeanwhile();
      toast.error("The mode could not be deleted", {
        description: modeError(error, "Try again."),
      });
    },
  });
  const busy = start.isPending || normal.isPending;

  if (isError && !data)
    return (
      <section aria-label="Modes" className="rounded-panel flex flex-wrap items-center justify-between gap-3 border p-4">
        <p role="alert" className="text-meta">Modes could not be loaded.</p>
        <Button size="sm" variant="outline" onClick={() => void refetch()}>Try again</Button>
      </section>
    );
  // Nothing an admin could do or read here.
  if (!data || (!owner && !data.modes.length)) return null;

  const { modes, running } = data;
  const edit = (mode: EngineMode) =>
    setDraft({ ...mode, revision: data.revision });

  return (
    <div className="space-y-6">
      {running ? (
        <RunningModePanel
          running={running}
          engineName={engineName}
          actions={
            owner ? (
              <>
                <Button size="sm" variant="outline" disabled={busy} onClick={() => setEnding({ mode: running, revision: data.revision })}>
                  {running.ends_at === null ? "Set an end time" : "Change end time"}
                </Button>
                <Button size="sm" disabled={busy} onClick={() => normal.mutate(data.revision)}>
                  Back to normal
                </Button>
              </>
            ) : null
          }
        />
      ) : null}
      <section aria-labelledby="modes-heading">
        <div className="mb-2 flex flex-wrap items-center justify-between gap-3">
          <div className={modes.length ? "min-w-0 flex-1" : "min-w-0 flex-1 basis-64"}>
            <h2 id="modes-heading" className="text-body font-semibold">Modes</h2>
            {modes.length === 0 ? (
              <p className="text-meta text-muted-foreground">
                Keep some engines out of use for a while, for example while this computer trains a model. People and apps read your reason.
              </p>
            ) : null}
          </div>
          {owner ? (
            <Button
              ref={makeButton}
              size="sm"
              variant="outline"
              onClick={() => setDraft({ id: null, name: "", reason: "", engines: [], revision: data.revision })}
            >
              Make a mode
            </Button>
          ) : null}
        </div>
        {modes.length ? (
          <ListCard labelledBy="modes-heading">
            {modes.map((mode) => {
              const on = running?.id === mode.id;
              const kept = `Keeps off ${joined(mode.engines.map(engineName))}`;
              return (
                <ListRow
                  key={mode.id}
                  lines={2}
                  title={mode.name}
                  meta={[kept, mode.reason || null]}
                  metaTitle={[kept, mode.reason].filter(Boolean).join(" · ")}
                  trailing={
                    owner ? (
                      <div className="flex items-center gap-1">
                        {on ? (
                          <span className="text-meta text-muted-foreground px-2">On now</span>
                        ) : (
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={busy}
                            aria-label={`Turn on ${mode.name}`}
                            onClick={() => start.mutate({ mode, revision: data.revision })}
                          >
                            Turn on
                          </Button>
                        )}
                        <OverflowMenu label={`Actions for ${mode.name}`}>
                          {on ? null : (
                            <OverflowMenuItem onSelect={() => setEnding({ mode, revision: data.revision })}>
                              Turn on with an end time
                            </OverflowMenuItem>
                          )}
                          <OverflowMenuItem onSelect={() => edit(mode)}>Edit mode</OverflowMenuItem>
                          {on ? null : (
                            <>
                              <OverflowMenuSeparator />
                              <OverflowMenuItem danger onSelect={() => setDeleting({ mode, revision: data.revision })}>
                                Delete mode
                              </OverflowMenuItem>
                            </>
                          )}
                        </OverflowMenu>
                      </div>
                    ) : on ? (
                      <span className="text-meta text-muted-foreground">On now</span>
                    ) : null
                  }
                />
              );
            })}
          </ListCard>
        ) : null}
      </section>
      <ConfirmDialog
        open={Boolean(deleting)}
        title={`Delete ${deleting?.mode.name ?? "mode"}?`}
        description="The engines themselves are not changed."
        confirmLabel="Delete mode"
        fallbackFocus={() => [makeButton.current]}
        onOpenChange={(open) => !open && setDeleting(null)}
        onConfirm={() => (deleting ? remove.mutateAsync(deleting).then(() => undefined) : undefined)}
      />
      {draft ? (
        <ModeDialog
          start={draft}
          engines={engines}
          engineName={engineName}
          on={running !== null && running.id === draft.id}
          reload={async () => {
            const fresh = await refetch();
            return fresh.isSuccess ? fresh.data.revision : null;
          }}
          onClose={() => setDraft(null)}
        />
      ) : null}
      {ending ? <EndTimeDialog {...ending} onChanged={changedMeanwhile} onClose={() => setEnding(null)} /> : null}
    </div>
  );
}

function ModeDialog({
  start,
  engines,
  engineName,
  on,
  reload,
  onClose,
}: {
  start: Draft;
  engines: Service[];
  engineName: (id: string) => string;
  on: boolean;
  reload: () => Promise<string | null>;
  onClose: () => void;
}) {
  const take = useTakeModes();
  const [draft, setDraft] = useState(start);
  const [problem, setProblem] = useState<string | null>(null);
  const save = useMutation({
    mutationFn: () => {
      const mode = { name: draft.name.trim(), reason: draft.reason.trim(), engines: draft.engines };
      return draft.id === null ? modesApi.create(mode) : modesApi.update(draft.id, mode, draft.revision);
    },
    onSuccess: (next) => {
      take(next);
      toast.success(draft.id === null ? "Mode saved" : "Mode changed");
      onClose();
    },
    onError: async (error) => {
      if (isConflict(error)) {
        const revision = await reload();
        if (revision) setDraft((current) => ({ ...current, revision }));
        setProblem("Settings changed somewhere else at the same time. Your changes are still here. Check them and save again.");
      } else {
        setProblem(modeError(error, "The mode could not be saved. Try again."));
      }
    },
  });
  // An engine that was removed since stays listed while the mode still names it.
  const listed = [
    ...engines
      .map((engine) => ({
        id: engine.id,
        does: humanCapabilities(engine.capabilities).join(", "),
        off: !engine.enabled,
      }))
      .sort((a, b) => Number(a.off) - Number(b.off) || engineName(a.id).localeCompare(engineName(b.id))),
    ...start.engines
      .filter((id) => !engines.some((engine) => engine.id === id))
      .map((id) => ({ id, does: "No longer set up", off: false })),
  ];
  const toggle = (id: string, checked: boolean) =>
    setDraft((current) => ({
      ...current,
      engines: checked ? [...current.engines, id] : current.engines.filter((engine) => engine !== id),
    }));
  const ready = draft.name.trim().length > 0 && draft.engines.length > 0;

  return (
    <Dialog open onOpenChange={(open) => !open && !save.isPending && onClose()}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-lg">
        <DialogHeader className="text-left">
          <DialogTitle>{draft.id === null ? "Make a mode" : `Edit ${start.name}`}</DialogTitle>
          <DialogDescription>
            {on
              ? "This mode is on, so a change takes effect at once."
              : "Nothing changes until you turn the mode on."}
          </DialogDescription>
        </DialogHeader>
        <form
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault();
            if (!ready || save.isPending) return;
            setProblem(null);
            save.mutate();
          }}
        >
          <Field label="Name">
            <Input
              value={draft.name}
              maxLength={60}
              placeholder="Reserved for training"
              disabled={save.isPending}
              onChange={(event) => setDraft({ ...draft, name: event.target.value })}
            />
          </Field>
          <Field
            label="Reason"
            help="People and apps read this when they ask for an engine that is off. Left empty, they read the name."
          >
            <Input
              value={draft.reason}
              maxLength={200}
              placeholder="Training a new voice, back tonight"
              disabled={save.isPending}
              onChange={(event) => setDraft({ ...draft, reason: event.target.value })}
            />
          </Field>
          <fieldset disabled={save.isPending} className="min-w-0">
            <legend className="mb-1.5 text-sm font-medium">Keep these engines off</legend>
            <ul className="rounded-control max-h-64 divide-y overflow-y-auto border">
              {listed.map(({ id, does, off }) => (
                <li key={id}>
                  <label className="hover:bg-muted/50 flex min-h-11 cursor-pointer items-center gap-3 px-3 py-1.5">
                    <Checkbox
                      checked={draft.engines.includes(id)}
                      disabled={save.isPending}
                      onCheckedChange={(checked) => toggle(id, checked === true)}
                    />
                    <span className="min-w-0">
                      <span className="text-body block break-words">{engineName(id)}</span>
                      {does || off ? (
                        <span className="text-meta text-muted-foreground block">
                          {[does, off ? "Already off" : ""].filter(Boolean).join(" · ")}
                        </span>
                      ) : null}
                    </span>
                  </label>
                </li>
              ))}
            </ul>
          </fieldset>
          {problem ? <p role="alert" className="text-meta text-danger">{problem}</p> : null}
          <DialogFooter>
            <Button type="button" variant="ghost" disabled={save.isPending} onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" disabled={!ready || save.isPending}>
              Save mode
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

/** Local "YYYY-MM-DDTHH:MM", the value a datetime-local field takes. */
function fieldTime(at: Date): string {
  const two = (value: number) => String(value).padStart(2, "0");
  return `${at.getFullYear()}-${two(at.getMonth() + 1)}-${two(at.getDate())}T${two(at.getHours())}:${two(at.getMinutes())}`;
}

/** When the mode is to end, and whether it then goes back to normal by itself. */
function EndTimeDialog({
  mode,
  revision,
  onChanged,
  onClose,
}: {
  mode: EngineMode | RunningMode;
  /** The state the person looked at when they opened this. */
  revision: string;
  onChanged: (mode: EngineMode | RunningMode) => Promise<void>;
  onClose: () => void;
}) {
  const take = useTakeModes();
  const on = "started_at" in mode;
  const saved = on && mode.ends_at !== null ? new Date(mode.ends_at * 1000) : null;
  const [value, setValue] = useState(() => (saved ? fieldTime(saved) : ""));
  const [switchBack, setSwitchBack] = useState(() => !saved || (on && mode.switch_back === true));
  const [problem, setProblem] = useState<string | null>(null);
  const id = useId();
  const save = useMutation({
    mutationFn: (endsAt: number | null) => modesApi.start(mode.id, revision, endsAt, endsAt !== null && switchBack),
    onSuccess: (next) => {
      take(next);
      onClose();
    },
    onError: async (error) => {
      if (isConflict(error)) {
        await onChanged(mode);
        setProblem("The modes changed meanwhile. Nothing was saved. Check the time and try again.");
      } else {
        setProblem(modeError(error, "The end time could not be saved. Try again."));
      }
    },
  });

  return (
    <Dialog open onOpenChange={(open) => !open && !save.isPending && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader className="text-left">
          <DialogTitle>{on ? "End time" : `Turn on ${mode.name}`}</DialogTitle>
          <DialogDescription>
            Until then the engines of this mode stay out of use. You can go back to normal earlier at any time.
          </DialogDescription>
        </DialogHeader>
        <form
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault();
            const at = new Date(value).getTime();
            if (!(at > Date.now())) {
              setProblem("Choose a time that is still to come.");
              return;
            }
            setProblem(null);
            save.mutate(Math.floor(at / 1000));
          }}
        >
          <Field label="End" error={problem ?? undefined}>
            <Input
              type="datetime-local"
              value={value}
              disabled={save.isPending}
              onChange={(event) => {
                setValue(event.target.value);
                setProblem(null);
              }}
            />
          </Field>
          <fieldset className="space-y-2">
            <legend id={`${id}-then`} className="text-body mb-2 font-medium">When the time comes</legend>
            <RadioGroup
              aria-labelledby={`${id}-then`}
              value={switchBack ? "back" : "remind"}
              onValueChange={(next) => setSwitchBack(next === "back")}
              disabled={save.isPending}
            >
              <div className="flex items-start gap-3">
                <RadioGroupItem id={`${id}-back`} value="back" aria-describedby={`${id}-back-help`} className="mt-1" />
                <div className="min-w-0 flex-1">
                  <Label htmlFor={`${id}-back`} className="text-body font-medium">Go back to normal</Label>
                  <p id={`${id}-back-help`} className="text-meta text-muted-foreground">
                    The engines may then use the graphics card again. Choose a time when your other work is surely done.
                  </p>
                </div>
              </div>
              <div className="flex items-start gap-3">
                <RadioGroupItem id={`${id}-remind`} value="remind" aria-describedby={`${id}-remind-help`} className="mt-1" />
                <div className="min-w-0 flex-1">
                  <Label htmlFor={`${id}-remind`} className="text-body font-medium">Only remind me</Label>
                  <p id={`${id}-remind-help`} className="text-meta text-muted-foreground">
                    The mode stays on until you go back to normal.
                  </p>
                </div>
              </div>
            </RadioGroup>
          </fieldset>
          <DialogFooter>
            {saved ? (
              <Button type="button" variant="ghost" disabled={save.isPending} onClick={() => save.mutate(null)}>
                Remove end time
              </Button>
            ) : (
              <Button type="button" variant="ghost" disabled={save.isPending} onClick={onClose}>
                Cancel
              </Button>
            )}
            <Button type="submit" disabled={!value || save.isPending}>
              {on ? "Save end time" : "Turn on"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
