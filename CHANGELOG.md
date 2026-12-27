# Changelog

All notable changes to Azizam are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Azizam has no
tagged release yet.

## Unreleased

### Added

- First public source release.
- Members can upload their own LoRA adapters (`.safetensors` only) when the owner turns on
  "members may upload adapters" (`GET`/`PUT /admin/api/operator/adapter-uploads`, off by default,
  with a size cap that defaults to 2 GiB). An upload is stored as a private Library asset of the
  person who made it, shown only to that person. It joins that person's pick-list when its
  architecture fits the workflow, and the gateway copies it into a gateway-owned folder of the
  engine's loras folder only when a request uses it. Deleting the asset removes the list entry and
  the copy. A file with an unknown architecture is stored but not offered, and the response says so.
  The body limit of `POST /me/api/adapters` is the size ceiling plus 1 MiB.
- The release gate's policy step fails when a tracked file holds a private
  (LAN or CGNAT) address, a home path or a non-documentation email address
  (`scripts/ci/public_leak_scan.py`).
- A chat `image_url` part can name an uploaded image by id instead of carrying it: `POST /v1/assets` stores one image
  (multipart, outside the JSON body limit), and `image_url.url` takes the returned `img_...` id. The gateway sends the
  engine a data URI after the owner check. An unknown or unreadable id answers 400 with the part named.
- A failed transcription now names its cause. The error body, the request record and the journal say what stopped
  (for example the speech engine stopped answering), the step (receive, probe, decode, plan, extract, send, read,
  merge, cleanup) and, for a long recording, the part (`piece 3 of 18`), and whether trying again can work. The
  request record also shows how a long recording was cut and how far it got. The record's `stt.chunked` flag is gone
  (it read "not chunked" for a recording that was cut and then failed). Status codes and error `code` values are
  unchanged. "Can try again" is cautious: a part is marked safe to send again only when the speech engine cannot have
  done the work, that is, the failure came before the whole part went out; after that no failure is marked safe, because
  a paid engine would charge a second time. A live transcription stream that fails
  after it has started now ends in an error event in the server's own words, and an error event written by the speech
  engine is replaced the same way, so the engine's text is never passed on or logged.

### Fixed

- The raw status page no longer shows a graphics card with an unknown memory reading as empty and green; it says that
  the reading is unavailable. The memory of the whole card is no longer called the memory of the model, and a list of
  engines that could not be read in full says so. "Audio" for a video workflow is marked as declared, not as measured.
- In a Docker Compose install, Status no longer reports "LiteLLM is not accepting
  connections" while chat works. The Status page and the model catalog probed the
  record's loopback default address instead of the address `AZIZAM_LITELLM_BASE_URL`
  names. Chat, Status and the catalog now read that variable through one function.
