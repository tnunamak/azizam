import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import { fixtureStateDir } from "./isolation";

const repo = path.resolve(__dirname, "../../..");
const localPython = path.join(repo, "venv/bin/python");
const python = process.env.UI_E2E_PYTHON ?? (existsSync(localPython) ? localPython : "python3");

/** What the gateway stores for a job that failed (gateway/frontend_shapes/media_job.py). The page tells it in words for people. */
export const TOO_BUSY = "The gateway is too busy to run this job now. Try again later.";
export const TOO_SLOW = "The backend did not finish this job in time.";
export const NOT_ACCEPTED = "The gateway did not accept this job's inputs.";
export const failedAs = (code: string, category: string, retryable: boolean) => ({
  error_info: { error_code: code, error_category: category, retryable },
});

/** Real jobs and kept requests in the disposable gateway (job_walks_seed.py). Returns the ids of the added jobs. */
export function seedWork(baseURL: string, commands: { add?: Record<string, unknown>[]; end?: Record<string, unknown>[] }): string[] {
  const state = fixtureStateDir(Number(new URL(baseURL).port));
  return JSON.parse(execFileSync(python, [path.join(__dirname, "../job_walks_seed.py"), state], {
    input: JSON.stringify(commands), encoding: "utf8", cwd: repo,
  }));
}
