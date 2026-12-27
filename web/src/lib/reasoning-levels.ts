/** The words a request may use for how long a model thinks, weakest first, as the gateway orders them. */
export const reasoningLevels = ["none", "minimal", "low", "medium", "high", "xhigh", "max"] as const;

const labels: Record<string, string> = {
  none: "Off", minimal: "Minimal", low: "Low", medium: "Medium", high: "High", xhigh: "Extra high", max: "Maximum",
};

/** A model may name a level of its own, which is shown as it is. */
export const levelLabel = (level: string) => labels[level] ?? level;
