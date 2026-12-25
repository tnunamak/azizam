/**
 * Songs and sounds have a route that holds the connection until they are made. A phone drops it when the person
 * switches apps, and the answer is lost. The same body can start a kept job instead, which the page follows and which
 * the person can leave.
 */
const JOBS_PATH = "/gateway/v1/media/jobs";

/** The job that makes the same as a route, from the same body. */
const INTENT_FOR_ROUTE: Readonly<Record<string, string>> = {
  "/v1/audio/generate": "audio.generate",
  "/openai/v1/audio/generate": "audio.generate",
};

/** What to send so that the work is kept, or null when this route has no job. */
export function keptRequest(path: string, body: unknown): { path: string; body: { intent: string; request: unknown } } | null {
  if (!Object.prototype.hasOwnProperty.call(INTENT_FOR_ROUTE, path)) return null;
  return { path: JOBS_PATH, body: { intent: INTENT_FOR_ROUTE[path], request: body } };
}

/**
 * Sends it once more when the first answer never came. Both carry the same key, so the gateway answers the same job
 * and makes nothing twice.
 */
export async function sendKept<T>(send: () => Promise<T>, isNetworkFailure: (error: unknown) => boolean): Promise<T> {
  try {
    return await send();
  } catch (error) {
    if (!isNetworkFailure(error)) throw error;
    return send();
  }
}
