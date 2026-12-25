import type { LongJob } from "@/components/jobs/job-notices";
import { personJobId } from "@/components/jobs/use-watched-job";
import type { WorkflowJob } from "./workflow-media";

/** The answer that accepted a workflow run, as the card in Try reads a job. `kind` is what the workflow makes. */
export function acceptedJob(job: WorkflowJob, kind: string): LongJob {
  const now = Math.floor(Date.now() / 1000);
  return {
    job_id: personJobId(job.id),
    intent: `${kind}.generate`,
    status: job.status,
    error: job.error,
    request_id: job.requestId,
    created_at: now,
    updated_at: now,
    assets: [],
  };
}
