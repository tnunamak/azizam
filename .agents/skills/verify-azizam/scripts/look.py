"""Look for one made thing in every place a person would look, with exact values.

One helper for all journeys: given what a request must have produced, it reads
Activity, Usage, the receipt by its link (the app's address and the person's),
the app's request list and detail, and — when the thing is a file — the job
card, the Library list and detail, and the download itself. Every place must
name the same request, model, app, status, token counts, cost and bytes.
After a delete or cancel, ``gone`` reads the same places again and each must
have let go of it.

Rows are appended as {name, ok, expected, saw} dicts, the shape verify.py
reports; a journey with its own claim printer passes ``say`` instead.
"""
import hashlib
import time
from urllib.parse import quote


def _pick(row, keys):
    return {key: (row or {}).get(key) for key in keys}


class Look:
    def __init__(self, run, prefix, rows=None, say=None):
        self.run, self.prefix, self.rows, self.say = run, prefix, rows, say

    def check(self, name, expected, saw, known=False):
        ok = expected == saw
        if self.say is not None:
            self.say(self.prefix + "/" + name, ok, expected, saw, known)
        else:
            self.rows.append({"name": self.prefix + "/" + name, "ok": ok,
                              "expected": str(expected)[:400], "saw": str(saw)[:400],
                              "known": known})
        return ok

    # -- the places ---------------------------------------------------------
    def activity(self, request_id):
        """The owner's Activity row for one request, or None."""
        before = None
        for _ in range(20):
            params = {"limit": 50}
            if before:
                params["before"] = before
            page = self.run.expect(
                self.run.client.get("/admin/api/activity/requests", params=params, timeout=5), 200).json()
            for row in page["records"]:
                if row["receipt"].get("request_id") == request_id:
                    return row
            before = page.get("next_cursor")
            if not before:
                return None
        return None

    def wait_activity(self, request_id, status=None, usage=True, seconds=10):
        deadline = time.monotonic() + seconds
        row = None
        while time.monotonic() < deadline:
            row = self.activity(request_id)
            receipt = (row or {}).get("receipt") or {}
            if row and (status is None or receipt.get("status") in status) \
                    and (not usage or receipt.get("usage")):
                return row
            time.sleep(0.25)
        return row

    def usage(self):
        return self.run.expect(
            self.run.client.get("/me/api/usage/summary?period=month&person=all", timeout=5), 200).json()

    def library(self):
        body = self.run.expect(self.run.client.get("/me/api/media", params={"limit": 100}), 200).json()
        return body.get("assets") or []

    # -- the rule -----------------------------------------------------------
    def everywhere(self, request_id, *, model=None, app_id=None, app_label=None,
                   status=("succeeded", "ok"), usage=None, local=True,
                   asset_id=None, kind=None, media_type=None, prompt=None,
                   download=None, job_id=None, fingerprint=None):
        """The same exact facts in Activity, Usage, both receipt addresses and
        the app's request list; and for a file, in its job card, the Library
        and the download. ``download`` is the exact bytes the engine made."""
        run = self.run
        row = self.wait_activity(request_id, status=status, usage=usage is not None)
        receipt = (row or {}).get("receipt") or {}
        want = {}
        if model is not None:
            want["requested_model"] = model
        if app_id is not None:
            want["app_id"] = app_id
        if usage is not None:
            want["usage"] = usage
        saw = _pick(receipt, want)
        if model is not None and not saw.get("requested_model"):
            saw["requested_model"] = (receipt.get("resolved_model")
                                      or (receipt.get("metadata") or {}).get("model"))
        # KNOWN on today's main: a media job's receipt names no model at
        # all (requested, resolved and metadata model are all missing), in
        # Activity, both receipt addresses, Usage and the request detail.
        # Exactly that missing model is known; a wrong model is red.
        self.check("activity", {**want, "status-in": sorted(status)},
                   {**saw, "status-in": sorted(status) if receipt.get("status") in status
                    else receipt.get("status")},
                   known=model is not None and saw.get("requested_model") is None)
        if app_label is not None:
            self.check("activity/app-label", app_label, (row or {}).get("app_label"))
        if local is not None:
            self.check("activity/cost", (local, None if local else "some"),
                       (receipt.get("served_locally"),
                        None if receipt.get("remote_spend") is None else "some"),
                       known=local and receipt.get("served_locally") is False
                       and receipt.get("remote_spend") is None)
        # The receipt by its link: the app's address and the person's.
        for name, reply in (
                ("receipt-link", run.app_http("GET", "/gateway/v1/receipts/" + quote(request_id, safe=""))),
                ("receipt-person", run.client.get("/me/api/receipts/" + quote(request_id, safe="")))):
            body = reply.json() if reply.status_code == 200 else {}
            inner = body.get("receipt") or body
            saw_model = (inner.get("requested_model") or inner.get("resolved_model")
                         or (inner.get("metadata") or {}).get("model"))
            self.check(name, (200, request_id, model, usage),
                       (reply.status_code, inner.get("request_id"), saw_model,
                        inner.get("usage") if usage is not None else None),
                       known=model is not None and saw_model is None)
            if local and name == "receipt-person":
                # The person's own copy says it itself; the app's copy speaks of tokens only.
                cost = (inner.get("served_locally", "absent"), inner.get("remote_spend", "absent"))
                self.check(name + "/cost", (True, None), cost, known=cost == (False, None))
        # The app's own list and detail name the same request, once.
        listed = run.app_http("GET", "/gateway/v1/requests", params={"limit": 100})
        items = (listed.json().get("requests") or []) if listed.status_code == 200 else []
        mine = [item for item in items if item.get("request_id") == request_id]
        self.check("requests-list", (200, 1), (listed.status_code, len(mine)))
        if mine and mine[0].get("record_id"):
            detail = run.app_http("GET", "/gateway/v1/requests/" + quote(mine[0]["record_id"], safe=""))
            body = detail.json() if detail.status_code == 200 else {}
            def find(value, keys):
                if isinstance(value, dict):
                    for key in keys:
                        if value.get(key):
                            return value[key]
                    for child in value.values():
                        found = find(child, keys)
                        if found:
                            return found
                if isinstance(value, list):
                    for child in value:
                        found = find(child, keys)
                        if found:
                            return found
                return None
            saw_model = find(body, ("requested_model", "resolved_model", "model"))
            self.check("requests-detail", (200, request_id, model),
                       (detail.status_code, find(body, ("request_id",)), saw_model),
                       known=model is not None and saw_model is None)
        # Usage: the same receipt, and the totals count it as local.
        summary = self.usage()
        shown = {r["request_id"]: r for r in summary.get("receipts") or []}
        usage_row = shown.get(request_id) or {}
        saw_model = (usage_row.get("requested_model") or usage_row.get("resolved_model")
                     or (usage_row.get("metadata") or {}).get("model"))
        self.check("usage/receipt", (model, usage, local),
                   (saw_model,
                    usage_row.get("usage") if usage is not None else None,
                    usage_row.get("served_locally") if local is not None else None),
                   known=model is not None and saw_model is None)
        if model is not None:
            by_model = [r for r in summary.get("by_model") or [] if r.get("model") == model]
            self.check("usage/by-model", (True, local),
                       (bool(by_model), bool(by_model) and by_model[0].get("local_requests", 0) > 0
                        if local else None),
                       known=not by_model)
        if asset_id is not None or job_id is not None:
            self.file_everywhere(request_id, asset_id=asset_id, kind=kind,
                                 media_type=media_type, prompt=prompt,
                                 download=download, job_id=job_id, fingerprint=fingerprint)
        return row

    def file_everywhere(self, request_id, *, asset_id=None, kind=None,
                        media_type=None, prompt=None, download=None, job_id=None, fingerprint=None):
        run = self.run
        items = self.library()
        mine = [item for item in items
                if (asset_id and item.get("asset_id") == asset_id)
                or (not asset_id and item.get("request_id") == request_id)]
        self.check("library", (1, asset_id, kind, media_type),
                   (len(mine), (mine[0].get("asset_id") if mine else None),
                    (mine[0].get("kind") if mine else None) if kind else None,
                    (mine[0].get("media_type") if mine else None) if media_type else None))
        if mine:
            item = mine[0]
            detail = run.client.get("/me/api/media/" + quote(item["asset_id"], safe=""))
            asset = (detail.json().get("asset") or {}) if detail.status_code == 200 else {}
            self.check("library/detail", (200, item["asset_id"], request_id,
                                          prompt if prompt is not None else asset.get("prompt")),
                       (detail.status_code, asset.get("asset_id"), asset.get("request_id"),
                        asset.get("prompt")))
            if download is not None:
                info = run.client.get("/me/api/media/" + quote(item["asset_id"], safe="") + "/download")
                url = (info.json().get("download_url") or "") if info.status_code == 200 else ""
                got = self._fetch(url) if url else None
                mark = fingerprint or (lambda data: hashlib.sha256(data).hexdigest())
                self.check("library/download", mark(download),
                           mark(got) if got is not None else None)
        if job_id:
            card = run.app_http("GET", "/gateway/v1/media/jobs/" + quote(job_id, safe=""))
            body = card.json() if card.status_code == 200 else {}
            self.check("job-card", (200, job_id, request_id),
                       (card.status_code, body.get("job_id") or body.get("id"),
                        body.get("request_id")))
            jobs = run.client.get("/me/api/jobs")
            rows = (jobs.json().get("jobs") or []) if jobs.status_code == 200 else []
            self.check("jobs-list", [job_id],
                       [r.get("job_id") for r in rows if r.get("job_id") == job_id])

    def _fetch(self, url):
        if url.startswith("http") and not url.startswith(self.run.url + "/"):
            return None  # a download address must stay on this gateway
        reply = self.run.client.get(url[len(self.run.url):] if url.startswith("http") else url)
        return reply.content if reply.status_code == 200 else None

    def gone(self, request_id=None, *, asset_id=None, job_id=None, video_id=None):
        """After a delete: the Library, the download, the job and the video
        address have let go of it. Activity keeps the record of the request."""
        run = self.run
        if asset_id:
            items = self.library()
            self.check("gone/library", [], [i.get("asset_id") for i in items
                                            if i.get("asset_id") == asset_id])
            detail = run.client.get("/me/api/media/" + quote(asset_id, safe=""))
            self.check("gone/library-detail", 404, detail.status_code)
            info = run.client.get("/me/api/media/" + quote(asset_id, safe="") + "/download")
            self.check("gone/download", 404, info.status_code)
        if job_id:
            card = run.app_http("GET", "/gateway/v1/media/jobs/" + quote(job_id, safe=""))
            body = card.json() if card.status_code == 200 else {}
            self.check("gone/job-card", (True, True),
                       (card.status_code == 404 or body.get("status") in ("deleted", "canceled"),
                        not (body.get("assets") or [])))
            jobs = run.client.get("/me/api/jobs")
            rows = (jobs.json().get("jobs") or []) if jobs.status_code == 200 else []
            self.check("gone/jobs-list", [], [r.get("job_id") for r in rows
                                             if r.get("job_id") == job_id
                                             and r.get("status") not in ("deleted", "canceled")])
        if video_id:
            reply = run.app_http("GET", "/openai/v1/videos/" + quote(video_id, safe=""))
            body = reply.json() if reply.status_code == 200 else {}
            self.check("gone/video", True,
                       reply.status_code == 404 or body.get("status") in ("deleted", "canceled"))
            content = run.app_http("GET", "/openai/v1/videos/" + quote(video_id, safe="") + "/content")
            self.check("gone/video-content", True, content.status_code in (404, 409, 410))
