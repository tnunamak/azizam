// Pure mapping from an Azizam `GET /v1/models` payload to chat-model descriptors.
// No Pi imports: this module is unit-testable on its own. Rules: Azizam model-metadata contract v1, "Client rules".

export const DEFAULT_CONTEXT_WINDOW = 128_000;
export const DEFAULT_MAX_TOKENS = 8_192;

export type InputModality = "text" | "image";

export interface ModelCost {
	input: number;
	output: number;
	cacheRead: number;
	cacheWrite: number;
}

export interface ChatModelInfo {
	id: string;
	name: string;
	reasoning: boolean;
	input: InputModality[];
	contextWindow: number;
	maxTokens: number;
	cost: ModelCost;
}

/** How the chat list was selected, from most to least precise. */
export type FilterMode = "contract" | "output-modalities" | "unfiltered";

export interface Catalog {
	mode: FilterMode;
	models: ChatModelInfo[];
	/** Entries skipped: not an object with a non-empty string `id`, or a duplicate id. */
	malformed: number;
}

type Json = Record<string, unknown>;

const isObject = (value: unknown): value is Json => typeof value === "object" && value !== null && !Array.isArray(value);

/** A positive safe integer after flooring; fractions below one and unsafe integers are invalid. */
const positiveInt = (value: unknown): number | undefined => {
	if (typeof value !== "number") return undefined;
	const n = Math.floor(value);
	return Number.isSafeInteger(n) && n > 0 ? n : undefined;
};

const stringArray = (value: unknown): string[] | undefined =>
	Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : undefined;

/** Per-token price (number or numeric string) -> USD per million tokens. */
const perMillion = (value: unknown): number | undefined => {
	const n = typeof value === "string" && value.trim() !== "" ? Number(value) : value;
	if (typeof n !== "number" || !Number.isFinite(n) || n < 0) return undefined;
	const scaled = n * 1_000_000;
	return Number.isFinite(scaled) ? scaled : undefined;
};

/** Cost is 0 unless the entry carries Vercel-style (`input`/`output`) or OpenRouter-style (`prompt`/`completion`) per-token `pricing`. */
function readCost(pricing: unknown): ModelCost {
	const p = isObject(pricing) ? pricing : {};
	return {
		input: perMillion(p.input) ?? perMillion(p.prompt) ?? 0,
		output: perMillion(p.output) ?? perMillion(p.completion) ?? 0,
		cacheRead: perMillion(p.input_cache_read) ?? 0,
		cacheWrite: perMillion(p.input_cache_write) ?? 0,
	};
}

function readInput(architecture: unknown): InputModality[] {
	const modalities = isObject(architecture) ? stringArray(architecture.input_modalities) : undefined;
	// Empty or unprovided metadata still uses the OpenAI-compatible text fallback.
	if (!modalities?.length) return ["text"];
	return (["text", "image"] as const).filter((modality) => modalities.includes(modality));
}

function toChatModel(entry: Json & { id: string }): ChatModelInfo {
	const contextWindow = positiveInt(entry.context_window) ?? DEFAULT_CONTEXT_WINDOW;
	const maxTokens = Math.min(positiveInt(entry.max_tokens) ?? DEFAULT_MAX_TOKENS, contextWindow);
	return {
		id: entry.id,
		name: entry.id,
		reasoning: stringArray(entry.tags)?.includes("reasoning") ?? false,
		input: readInput(entry.architecture),
		contextWindow,
		maxTokens,
		cost: readCost(entry.pricing),
	};
}

function outputsOnlyText(entry: Json): boolean {
	// Match the raw array: filtering out non-strings first would turn ["text", null] into ["text"].
	const out = isObject(entry.architecture) ? entry.architecture.output_modalities : undefined;
	return Array.isArray(out) && out.length === 1 && out[0] === "text";
}

/**
 * Select and map chat models from a `/v1/models` response body.
 * - Any entry has a nonblank string `type`: contract gateway; keep `type === "language"` (entries without `type` are unknown, so dropped).
 * - No `type` anywhere, but `architecture.output_modalities` present: keep entries whose outputs are exactly ["text"].
 * - No metadata at all: keep everything.
 * Explicit input lists with no Pi-supported modality are skipped. Missing input metadata defaults to text.
 * Malformed entries are skipped. Throws for a wrong body shape or a nonempty list with no usable model IDs.
 */
export function parseModelList(body: unknown): Catalog {
	const data = isObject(body) ? body.data : undefined;
	if (!Array.isArray(data)) throw new Error("response has no `data` array (is this an OpenAI-compatible /models endpoint?)");

	const seen = new Set<string>();
	const entries: (Json & { id: string })[] = [];
	for (const item of data) {
		if (!isObject(item) || typeof item.id !== "string" || item.id.trim() === "") continue;
		seen.add(item.id);
		entries.push(item as Json & { id: string });
	}
	if (data.length > 0 && entries.length === 0) {
		throw new Error("response contains no valid model entries: expected a nonblank string model id");
	}
	const malformed = data.length - seen.size;

	let mode: FilterMode;
	let selected: (Json & { id: string })[];
	if (entries.some((e) => typeof e.type === "string" && e.type.trim() !== "")) {
		mode = "contract";
		selected = entries.filter((e) => e.type === "language");
	} else if (entries.some((e) => isObject(e.architecture) && Array.isArray(e.architecture.output_modalities))) {
		mode = "output-modalities";
		selected = entries.filter(outputsOnlyText);
	} else {
		mode = "unfiltered";
		selected = entries;
	}
	// Resolve the catalog mode before deduplication so a less informative row
	// cannot hide metadata on another row with the same ID. Keep the first
	// usable row per ID in gateway order.
	const models: ChatModelInfo[] = [];
	seen.clear();
	for (const entry of selected) {
		if (seen.has(entry.id)) continue;
		const model = toChatModel(entry);
		if (model.input.length > 0) {
			seen.add(entry.id);
			models.push(model);
		}
	}
	return { mode, models, malformed };
}
