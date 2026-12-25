/**
 * What a page may tell a person about a failure. The gateway's own sentences are for people; the text of the program
 * behind it is not. A page shows the first and never the second, which stays under Technical details.
 */

export const COULD_NOT_MAKE = "We couldn’t make this";
export const UNKNOWN_REASON =
  "Something went wrong and we don’t know what. Your words are still here. Try again.";
/** Work that goes on past ten minutes. */
export const MUCH_LONGER =
  "This is taking much longer than usual. It is still being made and will be in your Library when it’s done.";
export const MUCH_LONGER_AFTER_S = 600;

/** Marks of text written for a program: identifiers, code, addresses, error classes. */
const FOR_PROGRAMS =
  /[{}<>[\]=\\|`]|\w_\w|:\/\/|\w\(|\w(?:Error|Exception)\b|\berror:|\btraceback\b|\bout of memory\b|\bHTTP \d{3}\b|\bstatus \d{3}\b|\bexit code\b/i;

/** The text when it reads as a sentence for a person, else null. */
export function sentenceForPeople(text: unknown): string | null {
  if (typeof text !== "string") return null;
  const sentence = text.trim();
  const whole = /^\p{Lu}.*\s.*[.!?]$/u.test(sentence) && sentence.length <= 300;
  return whole && !FOR_PROGRAMS.test(sentence) ? sentence : null;
}

type FailureDetails = { layer?: unknown; ui_message?: unknown };

/**
 * The gateway's sentence in a refused request, or null. An answer that names the layer that stopped it comes from the
 * gateway. Without one, a server error (500, 502, 504) can carry the text of the program behind the gateway, so it is
 * not shown; 503 is the gateway's own word for "not now".
 */
export function refusalSentence(status: number, payload: unknown): string | null {
  const error = (payload as { error?: { message?: unknown; details?: FailureDetails | null } } | null)?.error;
  if (!error || typeof error !== "object") return null;
  const layer = error.details?.layer;
  if (layer === "unknown") return null;
  if (typeof layer !== "string" && status >= 500 && status !== 503) return null;
  return sentenceForPeople(error.details?.ui_message) ?? sentenceForPeople(error.message);
}

/** Whether the same request can work the next time. A request that was refused for what it asks cannot. */
export function sameRequestCanWork(status: number): boolean {
  return status >= 500 || status === 408 || status === 409 || status === 425 || status === 429;
}
