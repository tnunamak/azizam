# Pages as a person sees them

A person opens a page and finds what was there yesterday: the same words, values and order, nothing cut off, on a computer and on a phone. When a page is changed on purpose, the change itself shows every line that is different.

## Sub-features

- Sixteen pages of the console, each with its tabs, folded parts and details panels, at 1280 and 390 pixels wide.
- The words, their order, what is chosen, pressed or closed, and each value beside its label. On Activity the order does not count: several rows come from the same second.
- What the layout does: text that is cut, a word broken in two, a page wider than the screen, a bar that is filled more or less than it says, a picture that is missing, a part that is not on the phone.

## How to get to it (user POV)

Open the console with some work in it: finished, failed and half finished, with long names, large numbers, a connected plan and a failed transcript.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py pages-as-a-person-sees-them --evidence-dir artifacts/verify-azizam
```

The lines a person should see are in `pages-seen.txt`. A place that differs is red, and the claim shows the lines. When you wanted the change, run the same command with `VERIFY_KEEP_PAGES=1` (this run is red once more and lists what changed), read the difference of the file as a person would, and commit it with your change.

## Gotchas and limits

- Times, sizes, addresses and ids are written by their kind (`<ago>`, `<size>`, `<id>`), so a value that goes missing is still seen, but a wrong time is not.
- The news on Status, the state of this computer and what a real engine reports are left out; how far a picture is and how long a queue is are put into the gateway's answers, because no engine here works at a set pace.
- Colours, spacing and pictures are not compared: look at the page for these.
- Looking changes nothing: the browser sends no request that would change the gateway. What a button does is checked in the other journeys.
- At most twenty things are opened on one page, each kind once. They are opened at the width of a computer; something that only a phone offers to open is listed, not opened.
- The order of the parts is compared for a computer. For a phone the check notices what is missing, added or cut, not two parts that changed places.
