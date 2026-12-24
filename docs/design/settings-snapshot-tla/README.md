# Settings a request uses after a save, model-checked

`SettingsSnapshot.tla` is a small model of the way from a saved setting to a request: the store, the reload, the published
snapshot, and the start of a request on a kept-open connection. The promise: a request that is sent after the owner was told
that a change is in use sees that change.

Run one file (no Java needed):

```
npx -y everystate@0.4.2 -config SettingsSnapshot.cfg SettingsSnapshot.tla
```

| File | What it shows | Result |
| --- | --- | --- |
| `SettingsSnapshot.cfg` | the code as built, on the plain asyncio loop | passes, 758,570 states |
| `SettingsSnapshot-uvloop.cfg` | the same on uvloop, which does not keep a request's context for reading | passes, 149,040 states |
| `SettingsSnapshot-broken-next-request.cfg` | a request keeps the settings it finds; it came in before the last response was closed | breaks `SeesWhatWasTold` |
| `SettingsSnapshot-broken-upload.cfg` | the same, after an earlier request on the connection sent a large upload | breaks `SeesWhatWasTold` |
| `SettingsSnapshot-broken-unlocked.cfg` | two reloads without `_RELOAD_LOCK`: the older one publishes last | breaks `SeesWhatWasTold` |

Each broken file must fail. The first two were the gateway until 2026-12-24.

All files use two connections, two reloads at a time and three versions of the settings.

| Step | Code |
| --- | --- |
| `Save` | the commit of a registry or config change in `admin.db` |
| `Read`, `Publish`, `Tell` | `proxy.reload_runtime_config` under `_RELOAD_LOCK`, `ConfigHome.publish`, the answer to the owner |
| `Start` | `SnapshotMiddleware` in `gateway/config_runtime.py` |
| `ResumeUpload`, `Finish` | `receive` and `on_response_complete` in uvicorn's `h11_impl.py` |

Not in the model: a reload that fails (the save is then not reported as applied), a second gateway process (there is one),
and readers that use the module names `config`, `VIDEO_ALIASES` and `AUDIO_ALIASES` in place of the snapshot. Those are set
after the publish and before the owner is told. `tests/test_settings_of_the_next_request.py` forces both orders on the real
web server and gateway.
