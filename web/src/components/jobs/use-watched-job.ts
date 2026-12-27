"use client";

import { useEffect, useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { acceptedJobAnswer } from "@/lib/accepted-job-answer";
import { useViewer } from "@/components/shell/session";
import { jobPollInterval, jobRequest, useJobOnScreen, type LongJob } from "./job-notices";
import { hasEnded, jobView } from "./job-view";

/** The video route writes a job's id with this in front; the person's own list of jobs does not. */
export const personJobId = (id: string) => id.replace(/^video_(?=mj_)/, "");

/**
 * One job, watched while its screen is open: asked again after 5 s, then less often, up to every 30 s. A hidden page
 * asks nothing and a page shown again asks at once. It reads the person's own list of jobs, as the notice does, so
 * both say the same. `readWithKey` is the other way to ask, for a visitor who has a key but no sign-in here.
 */
export function useWatchedJob(first: LongJob, readWithKey?: (signal?: AbortSignal) => Promise<LongJob>, acceptedInitially = true) {
  const viewer = useViewer();
  const queryClient = useQueryClient();
  const jobId = first.job_id;
  const signedIn = Boolean(viewer.authenticated && viewer.id);
  const over = hasEnded(jobView(first).state);
  useJobOnScreen(jobId);
  // Answers in a row that said nothing new, a failed one included: the page then asks less often.
  const same = useRef({ words: "", count: 0 });
  const { data, error, isError, refetch } = useQuery({
    queryKey: ["person-job", viewer.id, jobId],
    enabled: !over,
    queryFn: async ({ signal }): Promise<{ job: LongJob }> => {
      const before = same.current;
      same.current = { ...before, count: before.count + 1 };
      const answer = await read(signal);
      const { state, ahead } = jobView(answer.job);
      const words = `${state} ${ahead}`;
      if (words !== before.words) same.current = { words, count: 0 };
      return answer;
    },
    retry: false,
    refetchOnWindowFocus: (query) =>
      query.state.data && hasEnded(jobView(query.state.data.job).state) ? false : "always",
    refetchInterval: (query) => {
      if (query.state.data && hasEnded(jobView(query.state.data.job).state)) return false;
      if (isGone(query.state.error)) return false;
      return jobPollInterval(true, same.current.count, 0);
    },
  });

  async function read(signal: AbortSignal): Promise<{ job: LongJob }> {
    if (signedIn || !readWithKey) {
      try {
        return await jobRequest<{ job: LongJob }>(`/me/api/jobs/${encodeURIComponent(jobId)}`, signal);
      } catch (failure) {
        if (!readWithKey || !isGone(failure)) throw failure;
      }
    }
    return { job: await readWithKey(signal) };
  }

  // The notice and the tiles on Home and in the Library learn of a new job now, not at their next look.
  useEffect(() => {
    if (over) return;
    void queryClient.invalidateQueries({ queryKey: ["person-jobs"] });
    void queryClient.invalidateQueries({ queryKey: ["account", "home"] });
  }, [over, jobId, queryClient]);

  const job = over ? first : (data?.job ?? first);
  const ended = hasEnded(jobView(job).state);
  useEffect(() => {
    if (!ended || over) return;
    void queryClient.invalidateQueries({ queryKey: ["library"] });
    void queryClient.invalidateQueries({ queryKey: ["account", "home"] });
  }, [ended, over, queryClient]);

  // `known`: the job is an answer, not only what the caller started with.
  // A Library deep link supplies an ID, not evidence of an accepted job until the first read.
  const temporaryReason = acceptedInitially || data !== undefined ? acceptedJobAnswer(error) : undefined;
  return { job, known: over || data !== undefined, ended, gone: isGone(error), unreachable: isError && !isGone(error) && typeof temporaryReason !== "string", temporaryReason, refetch };
}

function isGone(error: unknown) {
  return (error as { status?: number } | null)?.status === 404;
}
