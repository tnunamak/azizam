import { expect, test } from "vitest";
import { acceptedJob } from "./accepted-job";
import { workflowJob } from "./workflow-media";
import { jobView } from "@/components/jobs/job-view";

test("a key-only response keeps the gateway's queue and making facts across polls", () => {
  const base = { object: "media.job", job_id: "mj_fixture", created_at: 100 };
  const queued = acceptedJob(workflowJob({ ...base, status: "queued", phase: "waiting", queue_position: 0, updated_at: 110 })!, "video");
  expect(queued).toMatchObject({ created_at: 100, updated_at: 110 });
  expect(jobView(queued)).toMatchObject({ state: "waiting", ahead: 0, makingSince: null });
  const running = (updated_at: number) => acceptedJob(workflowJob({
    ...base, status: "running", phase: "making", updated_at, making_started_at: 115, typical_seconds: 42, progress: 20,
  })!, "video");
  expect(jobView(running(120), 99)).toMatchObject({ state: "making", makingSince: 115, typicalSeconds: 42, progress: 20 });
  expect(jobView(running(130)).makingSince).toBe(115);
});
test("no gateway timing evidence is not an invented making time", () => {
  const job = acceptedJob(workflowJob({ object: "video", id: "video_fixture", status: "in_progress", phase: "wrong", making_started_at: "secret", queue_position: -1, typical_seconds: -2 })!, "video");
  expect(jobView(job)).toMatchObject({ makingSince: null, typicalSeconds: null, ahead: null, progress: null });
  expect(job.created_at).toBe(0);
});

test("key-only work preserves public failure and explicit retryability",()=>{
 const job=acceptedJob(workflowJob({object:"media.job",job_id:"mj_fixture",status:"failed",error:"raw_error",error_category:"capacity",error_details:{layer:"gateway",ui_message:"The request cannot run again."},retryable:false})!,"music");
 expect(jobView(job)).toMatchObject({state:"failed",reason:"The request cannot run again.",sameCanWork:false});
});
