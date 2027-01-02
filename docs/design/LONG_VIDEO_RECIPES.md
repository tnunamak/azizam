# A video of a minute or more from one picture

You give one picture. You get one finished video of more than 60 seconds, with sound, and you do nothing in between.

This note says which chain makes it for each kind of video, what the choice rests on, what has never been shown, and what
happens when a clip is bad. State of the evidence: 26 December 2026. **`still-minute` has made its first
film of 66 seconds (one person at a table, RTX 3090); the other three recipes have not had a full run.** The other figures of the
engine side were measured per clip (October 2026, RTX 3090).

## The answer per kind of video

| Kind | Chain | State |
|---|---|---|
| Still subject: portrait, animal, landscape, product | Loops on one picture: `still-minute` (LTX 2.5), or `still-minute-fine` (MiniMax H3) | Built. `still-minute` has made a 66-second film; the first run of the other is open. Only `still-minute` is offered unless you name the other |
| One person who speaks or sings to a sound | The same loop, each clip moved by its own part of the sound: `voice-minute`, `voice-minute-fine` | Built, not offered unless you name them (`offered: false`). First run open; lips are the risk |
| Movement: a walk, a ride, a camera that travels | None that works unattended today | Not built. One candidate, see below |
| A film with cuts | Shots made separately from one master picture, then hard cuts: `film-with-cuts` | Built and offered. Two films made (1 January 2027), see below; people report "watchable, not flawless", with retakes chosen by hand |

## Why a loop on one picture

A chain that starts each clip on the last frame of the one before adds the errors of every clip. The published chains that do
only that lose the face or the colours, most of them within the first minute; one that was tied to its first clip again and
again held a face for 104 seconds (see "Movement"). A clip that **starts and ends on the picture you gave** cannot
hand an error on: every clip starts clean. The price is that the scene comes back to its first pose at every join, so it
suits subjects that stay where they are.

- Published: nine minutes from one still with MiniMax H3, measured at each join (1.0 to 1.3 of 255 grey levels from the still).
- Ours, one clip per model, same picture first and last, 5 s, 960 wide, on an RTX 3090:

| | First frame from the picture | Last frame | Farthest moment | Largest step over the usual one | Brightness drift |
|---|---|---|---|---|---|
| LTX 2.5 | 0.4 | 2.2 | 5.9 | 6.3 | 2.6 |
| MiniMax H3 | 0.4 | 0.55 | 6.4 | 1.9 | small |

(Mean difference in grey levels, 0 to 255, on 96-pixel pictures.) A clip that ends on another picture reads about 21, so the
limit of 5 separates the two clearly. LTX 2.5 makes its first four frames darker; the recipe drops them. The service compares in
colour, and after those dropped frames: the same clips then read 2.5 (LTX 2.5) and 1.2 (H3) at the start, 2.1 and 1.2 at the end,
and 5.3 and 4.8 in the place of the last frame that differs most.

This is the best-supported chain, not a proven best one: no publication compares these chains on the same picture. The first run
should therefore put `still-minute` beside `still-minute-fine` and beside one long clip of each model.

## Which model: the licence decides

**MiniMax H3 may not be used in the USA, the EU, the UK or South Korea, and its outputs may not be shown there**
([licence](https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/12253298adb81e36757eabebb81d2ba1c0cc70cc/LICENSE), clause V.4). It
gives the better picture. Anyone there needs a written licence from MiniMax first. So the recipes come in pairs:

- `still-minute`, `voice-minute`: LTX 2.5. Its licence has no excluded countries and is free below USD 10 million yearly
  revenue. A published video must say that a machine made it, and the model may not serve a product that competes with the maker's.
- `still-minute-fine`, `voice-minute-fine`: MiniMax H3. Offer them only where its licence, or a written one, covers you.

Without `offer` in its config the service offers `still-minute` only. The others must be named there.

## The steps of a loop

`engines/long_video_server.py` does this; `engines/long_video_recipes.json` holds every number.

1. **Fit the picture** to the nearest size of the recipe (wide, upright or square), cropped in the middle. Doing it once, before
   the model, avoids that a model stretches the first picture and crops the last one.
2. **Write the words.** A model that sees the picture first names its kind — person, animal, landscape, product or other — then
   describes it and gives one small movement per clip. The recipe holds, per kind, the rules for good movements, what to leave
   alone and spare movements (`words.kinds`, checked in `engines/long_video_words.py`): a landscape keeps moving with no pose
   (water, mist, leaves, clouds), an animal breathes and turns its ears, eyes and head but takes no step and opens no mouth, a
   product stays rigid with its shape unchanged while only light, a reflection, steam or a background out of focus moves, and a
   person stays where they are with hair, cloth and hands left alone. Every movement that comes back is checked in code against
   whole-word rules in the recipe data: one that names something to leave alone, a camera movement, a new thing or person, text
   or somebody leaving is dropped and a spare of that kind takes its place, and so is a doubled one, so neighbours never repeat.
   The person's wish wins over the kind where it can be done; a wish that would break the loop — somebody leaves, the camera
   travels — is left out of the words and the job's report says so in one plain sentence. Without a seeing model, or when its
   answer is broken or names no known kind, the recipe's own words serve and the film is still made.
3. **With a sound:** cut it at its quietest places into parts that the model's frame grid allows (3 to 6 s for LTX 2.5, 5 to 7 s
   for H3), and transcribe each part once for the prompt.
4. **Make each clip** as an ordinary gateway job. Clips are kept on disk; a restart continues.
5. **Check each clip** at once, on the processor (a few seconds each):

| Check | Limit | Hard |
|---|---|---|
| Number of frames | exactly the ordered ones | yes |
| First kept frame and last frame against the picture | 9 | yes |
| Last frame against the clip's own first one (the join that a viewer sees) | 4 | yes |
| The place of the last frame that differs most (an eighth of the picture each way) | 30 | no |
| Top, left and right border since the first frame (something comes into the picture) | 14 | no |
| Movement: farthest from the clip's own first frame | at least 1.2 | no |
| Change of the mean red, green or blue since the first frame | 8 | no |
| Farthest moment from the picture | at most 20 (keeps the framing) | yes |
| Largest step between two frames, over the usual step | 12 | no |
| Flash of one frame | 2 | no |
| Brightness since the first frame (LTX 2.5) | 5 | no |

   The limits for LTX 2.5 come from its first real films (26 December 2026). There the model showed all of every clip about 4 levels
   darker than the picture, the same in each clip. Against the picture a clip reads 4.3 to 4.8, but its end reads only 1.5 to 1.9
   against its own start, and that is what a viewer sees at a join. The farthest moment read 5 to 10; another picture reads 21.
   In six tries a lock of hair or a curtain came in from outside; the border then read 15 to 98, and at most 4.5 in all other clips.
   Steam from a cup that leaves at the top reads 9 to 13 (1 January 2027) and is no fault, so the limit is 14.
   The cause of the hair was the words ("a strand of her hair shifts"): every seed overdid it. So a new try takes the words of a part that
   passed, and the model that writes the words is told to leave hair, curtains, cloth and hands
   alone ("her fingers tighten a touch" became a thumbs-up, which no check sees). MiniMax H3 has no film yet. Known to pass today: a face or another small place that changes in mid-clip, a flash of three frames or more,
   and the join in the finished file, which is measured only for its length. The flash check holds one frame against its two
   neighbours, and two frames in a row against the frame before and the frame after both, when both are lighter or both darker
   than those two; so a fade, or a change that stays at a new level, reads no higher than one frame against its neighbours.
6. **A bad clip** is made again with another seed and the words of a part that passed: up to 3 tries, 4 with a sound. After that:
   - loop without sound: a good clip from elsewhere in the video stands in for it, also one that is made later: the least used one,
     and of those the farthest away. This is for at most a third of the parts (`most_repeated`). After that a part keeps its own best
     try, if that has soft faults only, and the report names them. It starts and ends on the same picture, so it fits. If three places have no usable clip and none
     is good yet, the job ends there, because the picture does not suit the recipe. It also fails when more than a third of the parts have
     no usable try at all;
   - with a sound: the try with the fewest soft faults is used, and the report names it. If all tries have a hard fault, the
     job fails in plain words, keeps the good clips, and the same request goes on from there.
7. **Join.** Neighbours overlap by 4 frames and are blended there; both rest on the picture. Without a given sound, that rest is
   measured first (`engines/long_video_joins.py`): the frames at the end of one clip and the start of the next that are no farther
   from the picture than a tenth of the clip's movement. The change from frame to frame says nothing here: on the first real film the
   grain changed each frame by 0.3 levels and a slow movement by 0.5. Resting frames are then cut, at most twice `most_cut_frames` at
   one join (12 for `still-minute`, 24 for `still-minute-fine`), and only while the frames that meet, and every pair the blend shows,
   are no farther apart than `join_limit` times the usual step inside a clip; the movement itself is never cut into, and when that cannot
   be shown nothing is cut. The number of clips is planned counting those cuts, so the ordered length is still reached, which can mean
   a few clips more; those the length turns out not to need are left out at the end, a repeat or a faulty one first. The report of a job says at each join how long the rest was before and after. A clip's own sound is cut with its picture
   and blended over the same 4 frames, so sound and picture stay together, after each clip's loudness moved at most 6 dB towards the
   middle one. A given sound is laid over the whole untouched, nothing is cut there because its length must not change, and the picture
   ends half a second after it. A clip without sound gets silence. More than
   12 clips are joined in groups first, without loss, so that memory does not grow with the length.
   Then the whole video is made up to 18 dB louder, towards a mean of -26 dB (`join.lift_sound`): LTX 2.5 makes a mountain stream at
   -42 dB, which nobody hears. Below -50 dB there is only room noise, and the video stays as it is.
   An engine that is away, full or stopped says nothing about a clip: the service waits, up to six hours, and uses no try. Waiting
   behind other people's work does not count against a clip either. If Azizam itself restarts, the next one follows the same job.
8. **Encode** once: H.264, crf 16, AAC 256 kbit/s, ready for streaming, with a comment in the file that a machine made it. The file is called ready only when it has exactly the
   expected frames and a sound of the same length.

Without a sound the length goes up to whole clips: 62 s asked gives 66 s with LTX 2.5 and 70 s with H3.

No model judges how good a clip looks: in a published test, choosing the more realistic of two videos was at chance for every
such model tried (45 to 51 %, people 86 %; Artifact-Bench). What no check here sees: a face that slowly turns glossy, weak
acting, a wrong hand in the middle of a clip, and lips that miss the sound. So a person looks once at the finished video before it
is published.

## Settings, files and time

ComfyUI `9cdcb79fe` (v0.48.0-16). All nodes are ComfyUI's own, KJNodes' resize and constant nodes, and nothing new. One card with
24 GB; the second stays free for the language model. Every file below belongs to workflows the gateway already ships.

| | `still-minute` | `still-minute-fine` | `voice-minute` | `voice-minute-fine` |
|---|---|---|---|---|
| Workflow | `video.generate.ltx-2.5-keyframes` | `video.generate.minimax-h3-keyframes` | `…ltx-2.5-keyframes-sound` | `…minimax-h3-keyframes-sound` |
| Sizes | 960x512, 512x960, 704x704 | 960x544, 544x960, 736x736 | as LTX 2.5 | as H3 |
| Frames at 24 fps | 121 (4 dropped) | 243 | 73 to 145 (4 dropped) | 124, 141, 158, 175 |
| Steps | 8 + 3 (two stages) | 8 | 8 + 3 | 8 |
| Sampler | euler_ancestral, fixed sigmas | res_multistep, simple | as LTX 2.5 | as H3 |
| Clips for 62 s | 14 | 7 | 11 to 22 | 9 to 13 |
| Time for one clip on an RTX 3090 | 40 s warm (measured) | 110 to 125 s for 124 frames (measured); about 4 to 5 min for 243 (estimate) | about 40 s (estimate) | about 2 to 3 min (estimate) |
| Time for 62 s, no clip repeated | about 10 min | about 30 min | about 10 min | about 30 min |

Memory: both model families run on the 3090 in these sizes today, with the weights streamed from host memory. 243 frames of H3
in one clip were accepted by the workflow, but its peak was not recorded. If the first run shows it does not fit, `frames` goes
back to 124: 13 clips, about 25 minutes.

LTX 2.5, repository `Lightricks/LTX-2.5` at `69ecadd4932572caf956135d41cbcdbd697aa442` (gated; the site hides the hashes, so these were read from the copies that
made the clips above; two of them agree with an open mirror):

| File | Bytes | SHA-256 |
|---|---|---|
| ltx-2.5-22b-distilled-transformer-comfy-int8-convrot | 21504034224 | c4279eeff115cbeaca494bd2183e7d768c38fe85a184dc6afbb7159157c44334 |
| gemma4-12b-with-proj-ltx-2.5-nvfp4, in place of the next row since release 187; from `Deadshot699/ltx-2.5-gemma4-12b-comfy-nvfp4`, `text_encoders/` | 10595300646 | 17328e50aeeaeb9f7278709211e8c17ec2a848b3ff6ae6f9d6caf8da17a238e4 |
| gemma4-12b-with-proj-ltx-2.5-comfy-int8-convrot, until release 186 | 15372971786 (tested copy; published now: 15372969374) | 09a89e084de1a149c3de60cfe9dfd3e5161967eb09eea39e806fcdeffdd568de |
| ltx-2.5-video-vae-bf16 | 1472223346 | 847e14ca7f3355debca0cea4eaa24ac0fbcdf0061da054ac89ca638a869ddba3 |
| ltx-2.5-audio-vae-bf16 | 364866540 | c52733d37f6a7fb7949c3dc0fb468c6cb2169e4d836983a73babb9f0d54837a5 |
| ltx-2.5-latent-spatial-upscaler-x2-bf16-1.0 | 995778752 | eb5a71fe4068ee87ccdb1c3aa635e547ca76bd2d30ae20ae889f2c325c0677e8 |

MiniMax H3, repository `Comfy-Org/MiniMax-H3` at `7361244d1a5a44bb6d1b3e72b9b2fe3d7bba968e`:

| File | Bytes | SHA-256 |
|---|---|---|
| minimax_h3_fl2va_pruned_w6a8, in place of the next row since release 189; published at `4b53a35191437de05370da548e59aeabe2a5a09a` | 15983746636 | ac746a2e41628ab25afd44d2b22a7fab8d7e66cd07a01bf89ed9d74b0d3f0c35 |
| minimax_h3_fl2va_pruned_int8_convrot, until release 188 | 20970379616 | e889202c41dafb67b10d67b97f0d8541508036a6090af23425a5c2615d03c47a |
| qwen3vl_32b_minimax_h3_nvfp4_awq | 15687142551 | 35a88d51044231fe332301d7a62aa81e3f2cba62febeb446e2c1e3e0ef76f2c6 |
| minimax_h3_video_vae_int8_convrot | 2811065184 | 52a2c8c73583c86e4f41cdcce3a6ad0ea562987bc0bf3d60a0cef5f5c8e60c0e |
| minimax_h3_audio_vae_fp32 | 605254808 | 8e505d95dd1561d47abd43d4238fd40d9bb1ae9e147ed0a4cba778d76ae4db48 |
| minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16 | 1956193000 | 2339acdf19bfe123f46b971ea35d367a84adb85de43627e1eceafa5a5b2b111e |

## Speech and song: what it rests on

- Shown: a four-minute sung video in 34 clips of about 7.5 s, every clip from the same clean still with its part of the song held
  in the model's sound (MiniMax H3, 16 GB card, about 30 minutes per clip, retakes picked by a person). Another user made 3:15 from
  24 clips. Nobody published how many clips are good at the first try.
- Lips: one user with 24 GB sees speech hold for 3 to 4 s and be clearly off by 8 s. So the parts are short.
- Known to fail: long held vowels, fast rap (never shown), a small or distant face.
- LTX 2.5 with a given sound: the technique is in the maker's own workflow for the version before it. No long result with 2.5 was
  found. This is the weakest link of `voice-minute`.
- The other free route, InfiniteTalk (Apache-2.0, on Wan 2.1), has the most takes of 1.5 to 6 minutes from different people, 30 to
  60 s of computing per second of video on an RTX 3090, and colours that shift after about a minute. It is the next candidate when
  the lips of `voice-minute` fail. It needs about 40 GB of new files.
- No measure of lip sync has a limit that separates good from bad. A person looks at the mouth once per video.

## Movement: why there is no recipe

Nobody but the makers of the tools has shown one moving take of more than 60 s on 24 GB in which the person stays the same.

- Best evidence: each clip continues the latent of the one before, and every third clip is tied to the first clip again. A face
  held for 104 s (likeness 0.75 to 0.89, against 0.31 without the tie). One seed, 832x480, an RTX 5090, a repeating path around one
  place ([study](https://github.com/matlowai/h3-long-video-research/blob/388b1bf5e10e25db76cbd8d3027b66870b40f1db/studies/u46_extend.md)).
- Pictures made beforehand and joined by first and last frame: the face held for 86 s on an RTX 3090, but nobody walked.
- It needs MiniMax H3, so its licence, and a node pack (Geiru Context Suite, GPL-3.0, `1dab2073`).
- What settles it: that chain with a walk of our own, two seeds, 90 s, on one RTX 3090, measured for the face.

Until then a long walk is best shown as a film with cuts.

## A film with cuts

`film-with-cuts` is offered since the second film made on a graphics card (1 January 2027: 63 seconds for 60 ordered, 32
minutes, the same person and room in all eight shots, close and wide views). It takes one picture and a sentence. The present loop can only hold one pose; this chain can walk, turn, and tell a small
story, because no shot has to come back to where it began.

1. **A shot list** from a model that sees the picture: 8 to 14 shots of 5 to 10 seconds, one action each, each with its
   framing, what the picture of that shot shows, and what moves. Two shots more than the ordered length needs are
   planned. The list is checked in code — the count, the lengths, and that leaving out the two spare shots still
   reaches the ordered length. A broken list is asked for once more, with the problem named, and then the job ends in
   plain words.
2. **One picture per shot.** The first shot is the master picture itself. Every later picture is edited **from the
   master picture**, never from another edit: with one editor, clean results fell from 11 of 12 to 1 of 12 to none of
   12 over three rounds of editing an edit. The edit workflow is named in the recipe, as data, and so is the
   picture-to-video workflow of the next step. A picture that is blank or cannot be read is made again with another
   seed, up to the recipe's tries. Nothing here checks that the face and clothes survived the edit; no measure we have
   can tell a close-up of the same person from a close-up of another. So the pictures of a job are kept, listed in
   its `report.json`, and the recipe setting `stop_after_pictures` stops the job there — ended, with the pictures
   named in its report — so a person can look at them before the long part runs. Turning the setting off and sending
   the same request again makes the pictures again, because the recipe is part of what makes a request the same one.
3. **One clip per shot**, starting on that shot's picture, with no end picture. The checks are the loop's checks
   without the ones that compare the end with the picture, which a shot must not pass, and without the one for the border:
   in the first film (1 January 2027) it took every arm and every move of the camera for something from outside, and 18 of 28
   clips were made for nothing. Two limits differ: movement is
   a hard fault, because a shot that does not move is the one thing this chain exists to avoid, and the farthest
   moment may go much farther from the picture, because a person who walks leaves the framing on purpose. A bad clip
   is made again with another seed, up to the recipe's tries. A shot with soft faults only keeps its best try, faults
   named; a shot that stays bad is left out if the film still reaches the ordered length, and the report names it and
   why. The shots that the length does not need wait until last (`shots.spares_last`), those whose picture is most like the shot
   beside them first, and are made only when another one fails. If too many shots are left out, the job ends in plain words and keeps the good shots.
4. **Hard cuts**, one length exact to the frame: the kept frames of the shots that are in the film, no frame shared
   and none blended. The natural sound of the place under the whole: each clip's own sound at an even loudness, as in a loop,
   faded over a few frames at each cut so the bed does not click. A clip without sound gets silence. The file is
   called ready only when it has exactly the expected frames and a sound of the same length.
5. **A restart goes on where it stopped** and makes nothing twice: the plan, the pictures and the clips stay in the
   job folder, and a repeated order is the same gateway job. Cancel works at every step. Pictures and clips leave
   the Library as they do today, as soon as they are kept here; only the finished film stays there.

The first film (1 January 2027, a potter at a bench, ten shots): person, clothes and room held in all ten, the hands really
worked, and nobody new came in. The weak point is the variety of views: of nine edits only the one from above changed the
side of the camera, and "a close-up" or "from her right side" stayed near the master. Other words for the camera ("photograph
from a new camera position") gave the same pictures in four tries, so the words are not the lever.

What it rests on: one edit of a clean master kept the person in 11 of 12 tries in published tests, while edits of
edits failed, and separate shots cannot hand an error on. The likeliest wrong assumption is that the edit keeps face
and clothes over 8 to 14 different framings. Nobody has published that test, and no code settles it: the pictures of
the first trial settle it, which is why they are kept and why the recipe can stop after them.

The cheapest honest first trial on one card with 24 GB: one clear picture of one person, head and shoulders, in a
room with something to walk to, and a sentence that asks for a walk and a small story. First run it with
`stop_after_pictures` on: 11 shots are planned for 62 seconds, so 10 pictures are edited, a few minutes at the edit
workflow's usual time. Look at every picture for the same face, hair, clothes and room, for hands, and for anybody
new. If the pictures hold, run it whole: 11 clips of about seven seconds, at the measured time of the loop's clips
scaled to their length, is roughly a quarter of an hour, and retakes add to that. In the film, look at the cuts, at
whether each shot really moves instead of returning to its first pose, at the sound bed across the cuts, and at any
shot the report says was left out.

## What the first run answered, and what is open

The first film: 26 December 2026, `still-minute`, one woman at a table, 960 x 512, 14 clips, 66 seconds with sound. One picture, one
person, one judge who looked at stills across the whole film; it says nothing yet about animals, landscapes or products.

1. **Time**: about 20 minutes for the first pass of 18 clips, 14 of them used. Two clips were made again (6 minutes) after somebody
   looked at the film.
2. **First tries**: 12 of 14 clips passed at once. The other two needed three tries in the first pass and two when made
   again, there because of the brightness.
3. **The checks had a hole.** The first pass counted as clean, but a lock of hair flew through one clip and a curtain through another.
   The check of the picture's border (`from_outside`) came from that. Look at a film before you trust the report.
4. **LTX 2.5 shows the whole clip about 4 grey levels darker than the picture**, also with a first-picture strength of 1. So a clip is
   compared with its own first frame (`end_from_start`, `light_drift`), and the limits against the picture are wide.
5. **Words become gestures.** "Fingers tighten around the cup" gave a thumbs-up. The request for the movements now says that hands stay
   where they are.

Open:

1. Does the stop at every join still disturb people, now that the resting frames at a join are measured and cut as far as the
   frames that meet allow (step 7 above), with the rest before and after in the report of each job? That has not been seen on a real
   film yet: the first film made this way, looked at across its joins, settles whether the beat is gone, whether a join jumps, and
   whether `most_cut_frames` and `join_limit` are set right. If a stop is still seen: movements that never quite end (wind, water,
   breathing), then an end picture held less strongly (`last_frame_strength` 0.3 instead of 1; the published advice for more movement).
2. Do 243 frames of H3 fit, and how long do they take?
3. With a sound: do the lips follow with LTX 2.5? If not, InfiniteTalk.

## Running the service

Give it an app key of the gateway, then add it in the gateway as a "Long video service". It then shows in the Library for a picture.

```json
{"port": 8045, "gateway_url": "http://127.0.0.1:5000", "key_file": "<file with the key, mode 0600>",
 "work_dir": "~/.cache/long-video", "offer": ["still-minute"]}
```

    python engines/long_video_server.py --config <config file>

The work folder needs about 200 MB per video, and up to a few GB for a moment while many clips are joined. Finished clips leave the Library again; only the finished video stays there.
