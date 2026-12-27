import { refusalSentence } from "./failure-words";

/** Accepted work may continue even when a status/content question is temporarily refused.
 * A real HTTP answer is not a dropped connection. null means no public sentence; undefined
 * means this is not a temporary answer about accepted work.
 */
export function acceptedJobAnswer(error: unknown): string | null | undefined {
  const answer = error as { status?: unknown; payload?: unknown } | null;
  if (typeof answer?.status !== "number" || ![429, 502, 503, 504].includes(answer.status)) return undefined;
  return refusalSentence(answer.status, answer.payload);
}
