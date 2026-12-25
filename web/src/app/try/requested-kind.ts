import { capabilityUiPresentation } from "@/lib/capability-words";
import { capabilityLabels } from "@/lib/terms";
import { withArticle } from "@/lib/workflow-media-input";

/**
 * A kind of work a link asks for that Try runs through a workflow. The words and the capabilities come from the gateway's
 * capability words (registry/capability_words.yml) and from the workflows it lists, so a kind that arrives with a new
 * workflow opens like the ones Try has always known.
 */
export type RequestedKind = {
  /** Lower case, for sentences: "No video is available to you right now." */
  noun: string;
  /** Catalog workflow capabilities that make this kind. */
  capabilities: string[];
  /** Said above the list while it holds only this kind. */
  showing: string;
  /** Try has no way to run this kind at all. */
  untryable: boolean;
};

const queryTabs: Readonly<Record<string, string>> = capabilityUiPresentation.query_tabs;
const kindCapabilities: Readonly<Record<string, readonly string[]>> = capabilityUiPresentation.kind_capabilities;
const labels: Readonly<Record<string, string>> = capabilityLabels;

const own = <T>(table: Readonly<Record<string, T>>, key: string): T | undefined =>
  Object.hasOwn(table, key) ? table[key] : undefined;

function words(capability: string): string {
  return (own(labels, capability) ?? capability.replace(/[_-]+/g, " ")).toLowerCase();
}

/** The tab the shipped words give a link's word, or undefined when they do not name it. */
export function wordTab(key: string): string | undefined {
  return own(queryTabs, key);
}

/** Whether the shipped words say what a link's word is. Any other word can only be a kind the listed workflows make. */
export function isKnownWord(key: string): boolean {
  return wordTab(key) !== undefined || own(labels, key) !== undefined;
}

/**
 * The kind of work a link's word asks for, or null when the word names a tab of its own, or nothing. `made` is what the
 * listed workflows make.
 */
export function requestedKind(key: string, made: ReadonlySet<string>): RequestedKind | null {
  const tab = wordTab(key);
  if (tab !== undefined && (tab !== "workflow" || key === "workflow")) return null;
  if (!isKnownWord(key) && !made.has(key)) return null;
  const capabilities = [...(own(kindCapabilities, key) ?? [key])];
  const noun = words(capabilities.length === 1 ? capabilities[0] : key);
  const makes = capabilities.filter((capability) => capability !== key).map(words);
  return {
    noun,
    capabilities,
    showing:
      capabilities.length > 1
        ? `Choose ${withArticle(noun)} workflow to make ${makes.join(" or ")}.`
        : `Showing ${noun} workflows.`,
    untryable: tab === undefined && !made.has(key),
  };
}
