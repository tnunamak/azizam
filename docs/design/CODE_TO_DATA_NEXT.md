# From code to data: what is left

State at main `cc607f3d5`, before the change this file came with. The test for each candidate is the one of AGENTS.md:
"could an operator have configured this through the same interface?" Yes: knowledge, a row to move. No: mechanism, it stays code.

**Result.** No model name and no workflow id is left in the Python code. The large functions of `proxy.py` are mechanism.
What was left is knowledge that is already data but is written **twice**, and the older read paths that keep the second copy
alive. The largest one was the video workflow table (rank 1), now gone.

## Ranked

"Cost today" is what a new model or workflow must touch because of the row. Rank: work saved per new workflow, then lines.

| # | Piece | Lines | Knowledge? | Cost today | Risk | How equality is proven |
|---|---|---|---|---|---|---|
| 1 | Video workflow facts: `videos.yml` `workflows` beside each manifest's `video` section | 188 data, ~70 code | yes | a second row of about 20 lines per workflow. Without it a new workflow could not switch to its picture variant on the job route, and could not make long clips on any route | middle: four routes read it | the frozen old handler with the frozen old rows against the new code, same engine bytes. **Done** |
| 2 | Owner video rows with `node_roles`: the graph filling in `_proxy_graph_video_create`, `_load_video_workflow_file`, `configured_facts`, `configured_input_targets`, `workflow_fact_source` | ~350 | yes, but only owners' rows use it now | nothing for a new workflow; two ways to fill one graph | middle: a stored row must be refused with a sentence, not half read | the same oracle, and a new workflow that uses every fact only a row could say. **Done** |
| 3 | Audio workflow facts: `audio.yml` `workflows` beside the manifests | 16 data, ~40 code | yes | a second row per workflow | low: 3 rows, one route | record the prompt of each row on both audio routes, then compare |
| 4 | Image graph roles: `images.yml` `graph_roles` beside `bindings.*.graph_roles` of a manifest | 14 data, ~100 code | yes | a second row for a workflow with a cut-out step or an ordered reference | low to middle: it moves digests that `output_spill_policy.yml` pins after a review | the prompt of each image workflow, before and after |
| 5 | `compatibility.yml` `limit_key_aliases`: 10 video names to workflow ids | 10 data, ~15 code | yes, and it can be computed from the manifest | none since rank 1, before it a long clip of a new workflow answered 404 | low | the computed map equals the table. **Done** |
| 6 | The `-edit` and `-inpaint` name rules beside `edit_of` and `inpaint_of` | ~40 | yes | none if the manifest declares it; the name rule can pick by accident | low | the pick of every shipped pair |
| 7 | The video job route: `_submit_video_media_job`, `_run_video_media_job`, `_proxy_graph_video_create` beside the general run core | ~1,000 | no: mechanism, twice | nothing per workflow; a fix must be made in two places | high: jobs in the queue, polling, cancel, receipts | the job rows, events and prompts of both paths |
| 8 | One submit, run, fail and resume function per media family | ~900 | no: mechanism, repeated | nothing per workflow; a new *family* needs a new set | high | as 7, for each family |

Looked at and left as code: the chain planner, segment and scene identity, subject selection (algorithms); the tables that
translate one wire format to another (protocol); `workflow_policy.yml` and `output_spill_policy.yml` (kept apart from the
manifests by decision, so a manifest cannot give itself trust). In the web app the capability words are generated from the
registry and no model name is written; `try/page.tsx` still names media families in many places and was not read line by line.

## Step 1, done: a video workflow is its manifest

`video.chain` in a manifest names its chain template and, if needed, its own segment length. `gateway/video_grid.py`
`workflow_rows` gives the routes one row per manifest, so the picture variant, the long variant and the published limits follow
from `video.variants`. The release ships no `videos.workflows` row. An owner's own row still wins, as before.

A new video workflow now needs its manifest and its graph. No Python, no settings row.

## Next steps, in this order

1. **Rank 5**, done: the name map is computed from the release's manifests. An owner's workflow that answers to a shipped name
   does not take that name in an access check, so the map does not read the live registry.
2. **Rank 3**: give audio manifests the length and default facts, read them as video does, delete the three rows.
3. **Rank 2**, done: a graph is filled from its manifest's binding only. A manifest needed two new things to say all a row
   could: `graph_roles.subject` (the nodes that pick a person; the two size nodes come from the map, first target of the width
   and height inputs, so bind those first to the node whose first output is the number) and the role `source_duration` (the
   seconds read of a source clip). A link that only a picture turns on, and a strength used when none is sent, are said by the
   picture **variant**, which has a graph of its own. A stored row that says `node_roles` or `subject_select` keeps its limits;
   those two keys are not read, and Settings says where the facts go. A row is not a workflow: one that existed only as a row
   answers "not available" until its owner saves it under Workflows with its graph and manifest, and Settings says that too. A saved manifest may still
   say `video.select_subject`: it loads and runs, but a request that picks a person gets a 400, and the page does not offer
   the pick, until its binding has `graph_roles.subject`. An
   owner's row holds only limits, and each limit it names wins over the manifest's, in one place
   (`video_grid.configured_row`) that both create routes, remix, edit and the published limits read. A raised limit ends at
   the `maximum` of the graph's own inputs. Still open: put those limits on the workflow's own record, and the table can go.
4. **Rank 4**: move the four roles into the manifests' `graph_roles`, review the four digests again.
5. **Rank 7**, one route at a time: submit first (validate and store a run of the core), then the runner, then delete the
   old create. Rank 8 gets smaller with each family that uses the core.
