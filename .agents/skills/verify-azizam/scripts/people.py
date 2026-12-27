"""A second person: invited, at work beside the owner, with a forgotten password, on leave and gone."""
import uuid

import httpx


class Browser:
    """One person's browser: its own cookies, and the page's own marks on each change."""

    def __init__(self, run):
        self.http = httpx.Client(base_url=run.url, headers={"origin": run.url}, trust_env=False, timeout=15, follow_redirects=False)
        self.marks, self.secrets = {}, run.secrets

    def ask(self, method, path, **body):
        answer = self.http.request(method, path, headers=self.marks, json=body or None)
        try:
            said = answer.json()
        except ValueError:
            said = {}
        return answer.status_code, said if isinstance(said, dict) else {}

    def me(self):
        """Who the page says is signed in. Also takes the mark that the page sends with a change."""
        said = self.ask("GET", "/me/api/session")[1]
        if said.get("csrf_token"):
            self.secrets.append(said["csrf_token"])
        self.marks = {"x-azizam-csrf": said.get("csrf_token") or "", "x-azizam-user-action": "1"}
        return said


def code_of(said):
    error = said.get("error")
    return error.get("code") if isinstance(error, dict) else error


def second_person(run, rows):
    """Adds one row for each claim."""
    friend, email = Browser(run), "friend@example.test"
    first, second = ("Fixture-" + uuid.uuid4().hex for _ in range(2))
    run.secrets += [first, second]

    def row(name, expected, saw):
        rows.append({"name": name, "ok": expected == saw, "expected": expected, "saw": saw})

    def owner(method, path, status=200, **body):
        return run.expect(run.client.request(method, "/admin/api" + path, headers=run.csrf, json=body or None), status).json()

    def chats(key):
        question = "fixture-person-" + uuid.uuid4().hex
        answer = run.success(question, key)
        return run.record(answer)["receipt"]

    def refused(key):
        answer = run.chat("fixture-person-" + uuid.uuid4().hex, key)
        return answer.status_code, code_of(answer.json())

    def sign_in(password):
        friend.marks = {}
        return friend.ask("POST", "/auth/api/login", email=email, password=password)

    def sign_out():
        friend.http.cookies.clear()

    run.first()
    owners = chats(run.key)
    plan = owner("GET", "/invites")["access_plans"][0]
    made = owner("POST", "/invites", email=email, expires_in=86400, access_plan=plan["id"])
    token = made["url"].split("token=")[1]
    run.secrets.append(token)

    # The invitation
    status, said = friend.ask("POST", "/auth/api/invite", token=token)
    row("invitation-says-what-it-is", (200, email, plan["name"]), (status, said.get("email"), (said.get("plan") or {}).get("name")))
    row("wrong-invitation-is-refused", True, friend.ask("POST", "/auth/api/invite", token=token[:-4] + "AAAA")[0] in (400, 404, 410))
    status, said = friend.ask("POST", "/auth/api/invite/accept", token=token, email=email, name="Fixture Friend", password=first)
    key = (said.get("credential") or {}).get("api_key") or ""
    run.secrets.append(key)
    row("accepted-with-a-key", (200, True), (status, bool(key)))
    again = Browser(run)
    status, _ = again.ask("POST", "/auth/api/invite/accept", token=token, email="other@example.test", name="Fixture Other", password=first)
    row("invitation-works-once", (True, 2), (status >= 400, len(owner("GET", "/people")["people"])))
    me = friend.me()
    row("signed-in-as-themselves", (True, "Fixture Friend", email, "none", plan["name"]),
        (me.get("authenticated"), *((me.get("user") or {}).get(k) for k in ("name", "email", "role")), ((me.get("user") or {}).get("access_plan") or {}).get("name")))

    # At work beside the owner
    mine = chats(key)
    status, made = friend.ask("POST", "/me/api/apps", name="fixture-friend-lamp")
    app = made.get("app") or made
    row("own-app", (201, "fixture-friend-lamp"), (status, app.get("name")))
    status, made = friend.ask("POST", f"/me/api/apps/{app.get('id')}/keys", label="Lamp key")
    lamp = (made.get("credential") or {}).get("api_key") or ""
    run.secrets.append(lamp)
    row("own-key", (201, True), (status, bool(lamp)))
    lamps = chats(lamp)
    row("request-belongs-to-the-app-of-the-key", app.get("id"), lamps["app_id"])
    status, renamed = friend.ask("PATCH", f"/me/api/apps/{app.get('id')}", name="fixture-friend-lantern")
    row("app-gets-another-name", (200, True), (status, "fixture-friend-lantern" in [a["name"] for a in friend.me()["apps"]]))

    def activity(browser):
        return {r["request_id"] for r in find(browser.ask("GET", "/me/api/activity?limit=100")[1]) if r.get("request_id")}
    row("sees-the-own-requests-and-no-other", {mine["request_id"], lamps["request_id"]}, activity(friend))
    row("own-request-opens", 200, friend.ask("GET", "/me/api/receipts/" + mine["request_id"])[0])
    row("request-of-the-owner-is-not-found", 404, friend.ask("GET", "/me/api/receipts/" + owners["request_id"])[0])
    row("pages-of-the-owner-stay-closed", (403, 403), tuple(friend.ask("GET", "/admin/api" + p)[0] for p in ("/people", "/activity/requests")))
    everything = {r["receipt"]["request_id"] for r in owner("GET", "/activity/requests?limit=100")["records"]}
    row("owner-sees-both", set(), {r["request_id"] for r in (owners, mine, lamps)} - everything)

    # A forgotten password
    sign_out()
    row("signed-out", False, friend.me().get("authenticated"))
    row("wrong-password-is-refused", 401, sign_in("Fixture-wrong-password")[0])
    row("signs-in-again", (200, True), (sign_in(first)[0], friend.me().get("authenticated")))
    person = next(p for p in owner("GET", "/people")["people"] if p.get("email") == email)["id"]
    link = owner("POST", f"/people/{person}/reset", expires_in=3600)["url"].split("reset=")[1]
    run.secrets.append(link)
    sign_out()
    row("new-password-by-link", 200, friend.ask("POST", "/auth/api/password-reset", token=link, password=second)[0])
    row("link-works-once", True, friend.ask("POST", "/auth/api/password-reset", token=link, password=first)[0] >= 400)
    row("only-the-new-password-works", (401, 200), (sign_in(first)[0], sign_in(second)[0]))
    row("keys-go-on-after-a-new-password", "succeeded", chats(key)["status"])

    # On leave, back, and gone
    owner("PATCH", f"/people/{person}", disabled=True)
    row("on-leave-no-key-works", ([401, 401], "succeeded"), ([refused(k)[0] for k in (key, lamp)], chats(run.key)["status"]))
    row("on-leave-no-sign-in", (True, False), (sign_in(second)[0] >= 400, bool(friend.me().get("authenticated"))))
    owner("PATCH", f"/people/{person}", disabled=False)
    # The keys of before stay ended. The person signs in and makes a new one.
    row("back-again", (200, 401, True), (sign_in(second)[0], refused(key)[0], app.get("id") in [a["id"] for a in friend.me()["apps"]]))
    fresh = (friend.ask("POST", f"/me/api/apps/{app.get('id')}/keys", label="Lamp key again")[1].get("credential") or {}).get("api_key") or ""
    run.secrets.append(fresh)
    row("a-new-key-works", "succeeded", chats(fresh)["status"])
    owner("DELETE", f"/people/{person}")
    row("gone", ([401, 401], [], True), ([refused(k)[0] for k in (key, fresh)], [p["email"] for p in owner("GET", "/people")["people"] if p.get("email") == email], sign_in(second)[0] >= 400))
    friend.http.close()
    again.http.close()


def find(value):
    """Every object in an answer, however deep."""
    if isinstance(value, dict):
        yield value
        value = list(value.values())
    for item in value if isinstance(value, list) else ():
        yield from find(item)
