import type { LongJob } from "@/components/jobs/job-notices";
import { personJobId } from "@/components/jobs/use-watched-job";
import type { WorkflowJob } from "./workflow-media";

/** The answer that accepted a workflow run, as the card in Try reads a job. `kind` is what the workflow makes. */
export function acceptedJob(job: WorkflowJob, kind: string): LongJob {
  return {
    job_id: personJobId(job.id),
    intent: `${kind}.generate`,
    status: job.status,
    error: job.error,
    error_category: job.error_category,
    error_details: job.error_details,
    retryable: job.retryable,
    request_id: job.requestId,
    created_at: job.created_at ?? 0,
    updated_at: job.updated_at ?? job.created_at ?? 0,
    phase: job.phase,
    queue_position: job.queue_position,
    making_started_at: job.making_started_at,
    typical_seconds: job.typical_seconds,
    progress: job.progress,
    assets: [],
  };
}
