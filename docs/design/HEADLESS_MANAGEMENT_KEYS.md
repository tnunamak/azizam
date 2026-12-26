# Headless management: everything the dashboard does, by API key

Status: design, 2026-12-18. Owner: the Azizam lead thread.

## The ask

The owner wants every dashboard operation to work through an API key, the way OpenRouter's
management keys work, without weakening the rule that an App and its keys belong to a person.
The first gap an agent hit: with an admin key it cannot make a Service App's runtime key, rotate it
or revoke it. The gateway answers `403 not_your_app`, because only the App's accountable person may
issue a key for it, and an admin key is not a person.

## Prior art (research job research-headless-mgmt-keys-20261218, official docs)

| Product | Management credential | Bound to | Scope | Can it run inference | Can it mint keys | Expiry |
|---|---|---|---|---|---|---|
| OpenRouter | Management API key | org or one workspace | read-write, read-only, or per-resource | no | inference keys only, never a wider management key | fixed at creation |
| Stripe | restricted key (`rk_`) | the account | per resource: none, read, write | it is the runtime key | only with the elevated "API keys" permission | edited in the Dashboard |
| OpenAI | Admin API key; project service account | org; project | the administration plane | no | yes, inside the org | org/project maximum lifetime |
| Anthropic | Console admin key | org, no scopes | everything administrative | no | manages developer keys; admin keys are made in the Console only | chosen at creation |
| GitHub | fine-grained PAT | **one person**, one resource owner | per permission, per repository | n/a | no | org maximum (366 days default) |
| LiteLLM | master key; virtual keys | the proxy; owner role | models, budget, routes | yes | yes (`/key/generate`) | virtual keys have `duration` |

What they share: the first management credential is made by a person in the dashboard; scope is a
container plus a read/write level; making keys is the sensitive power and a management key never
mints a wider one; the secret is shown once and rotation is "make new, revoke old"; audit is a
first-class read. Where they differ, the deciding question for us is who the key acts as. The
org-level products (OpenRouter, OpenAI, Anthropic) have an org that owns resources. Azizam has no
org: an App answers to a person (product decision 2026-10-07, ownership by principal). GitHub is the
product with the same shape, and its answer is a key that acts as the person who made it, narrowed by
scope.

## Decision: a person key

A **management key** is a control-plane key that acts as the person who made it.

- It is a `credentials` row with `subject_kind = "user"`, `subject_id` = the person, and
  `scopes_json` = `["manage"]`, `["read"]` or `["apps"]` (a setup key, below). The storage already allows this subject kind for
  control-plane keys (`admin_store.create_credential_hash`, subject invariants).
- `AdminAuthenticator` already turns such a row into `AdminContext(actor_kind="user",
  actor_id=<person>, roles=<the person's live roles>, auth_method="bearer")`. Every permission check in
  `admin_runtime` reads those fields, so the key passes exactly the checks its person passes, and no
  others. `_require_accountable_person` passes for an App that answers to that person, and still refuses
  an App that answers to someone else. That is the personal-ownership protection, unchanged.
- The key stops working the moment its person loses the role (the existing `effective_admin_roles`
  rule with `minted_by`), is removed, or the key expires or is revoked.

Rejected: letting an admin (service-account) key be an App's accountable person. It would make
"who spends" a machine, which the ownership model refuses, and it would give every admin key power
over every App.

### Rules

1. **Made in the browser only.** A management key is made from a signed-in browser session with a
   recent sign-in (the route goes in `step_up.SENSITIVE_ROUTES`). A key never makes a key: a request
   authenticated by any key (`auth_method != "session"`) to the mint route gets
   `403 key_cannot_make_keys`. Same for `POST /admin/api/admin-keys` when the caller is a management
   key. (Existing service-account admin keys keep their current behaviour; changing them is a separate
   decision.)
2. **Always for yourself.** The mint route takes no person id. The key's subject is the signed-in
   person.
3. **Two access levels.** `manage`: every operation the person can do in the dashboard. `read`: only
   `GET`/`HEAD`; any other method gets `403 read_only_key`. Both planes ask one function,
   `gateway/management_keys.py::authorize`, before any handler runs; no route checks the level itself.
   A third level, `apps`, came later: see "Setup keys".
4. **A key ends after 90 days unless its person picks another time, or none.** 1 to 366 days, or `"never"`
   (changed 2026-12-26 at the owner's wish; before, an end was required). GitHub's personal tokens and Cloudflare's
   API tokens offer "no expiration" the same way. No end must be asked for by name: a missing value means 90 days.
   The end of a live key can be moved from the Account page, counted from now, and the key stays the same. This needs
   a recent browser sign-in, as making a key does; a key can never move its own end. An ended key stays ended.
   Rotation is "make a new key, revoke the old one".
5. **Control plane only.** The data plane (`/v1/...`) accepts App keys only, as today. A management key
   sent to `/v1` is refused with a message that says to use an App key.
6. **Step-up does not ask a key.** `step_up.py` already treats a key as its own proof. A management key
   can therefore do the owner's risky actions if its person is the owner. This is the owner's explicit
   ask ("everything through an API key"); the protection is rule 1 (only a fresh browser sign-in makes
   one) plus expiry and revocation.
7. **Audit names the person and the key.** The audit actor is the person; the label reads
   "Ada · key build-agent" and the metadata carries the credential id, so Activity → Changes shows
   which key acted.
8. **Shown once.** The secret is in the create response only, like every Azizam key.

## Setup keys

Status: built, 2026-12-24. An agent that sets up a new App needed a `manage` key of the owner, which is power
over everything. A **setup key** (`scopes_json = ["apps"]`) can make service Apps and access plans for them, and
manage only what it made. The calls and refusals are in `docs/ops/HEADLESS_ACCESS.md`.

- **Refused by default.** `SETUP_KEY_ROUTES` in `gateway/management_keys.py` lists the 13 routes it may call, by
  method and route template. Any other route, on either plane, answers `403 setup_key_only`. A test calls every
  route of the running gateway with such a key, so a route added later is refused until someone lists it.
- **What it made is a record.** `setup_key_objects(object_id, credential_id)` holds each App and plan the key
  made. Nothing else recorded it: an App names only its accountable person, and the audit log is history, not
  authority. `authorize` checks each id in the address against the record, and answers a thing the key did not
  make as it answers a thing that does not exist.
- **The owner's, on every call.** `authorize` first asks whether the key is live and its person is still the owner.
  If not, reads and writes alike answer `401 management_key_ended`.
- **Checked again in the write.** Each writer takes `key=` and asks the same in its own transaction, and that the
  object is still the key's (`management_keys.require_*`).
- **Never wider than its person.** A plan is refused if it allows anything the person's own plan does not. A
  request is held to both plans anyway (`policy.EffectiveAccess`); refusing the plan also stops it from starting
  to work on the day the person's plan grows. Direct engine access is always refused.
- **A person has the last word.** Any change to an App or plan drops its row in `setup_key_objects`. Database
  triggers do that (`setup_key_*`), so it holds for every writer; only the key's own change writes the row again, in
  the same transaction. An App is in reach only while its plan is too. So after a person moves or changes the App, or
  widens its plan, or lets the App name people, the key adds no App key and no trusted address there: those give what
  the plan gives. A plan that a person, an invitation, a setting or another App uses cannot be changed by the key.
- **An App in reach, with all its keys.** The key can revoke any App key and remove any trusted address of an App in
  its reach, also one that the owner added by hand. The record names Apps, not their keys.
- **Scopes in the request give nothing.** An App key made with `scopes` such as `manage` stays an App key: both
  planes accept a management key only when it belongs to a person (`subject_kind`), before they read its scopes.
- **The owner only.** Making an access plan is the owner's, so for anyone else this key could do nothing.
- **No exception for automation keys.** They belong to no person, so they still add no App key.

Known limits. A new setup key does not take over the Apps of an old one. An App key belongs to its App, so App keys
and trusted addresses that the App already has follow a plan that a person widens, also those the setup key made. A
key cannot revoke App keys of an App that left it; the owner does. The key learns that an address or a plan name is
taken, and which fields of its person's plan are narrower than what it asked for. It can make any number of Apps; the
person's spending limits cover them all together. It must be told the model's name.

## Slices

1. **Mint, use, revoke (admin API).** `POST /me/api/management-keys` (session only, step-up),
   `GET /me/api/management-keys` (the person's own, no secrets), `DELETE /me/api/management-keys/{id}`.
   The authenticator enforces `read` and expiry and adds the key label to the audit actor; the two mint
   routes refuse keys. Acceptance test, through HTTP: a management key made by an App's accountable
   person creates a Service App, issues its runtime key, rotates it and revokes it; the same calls with
   an admin key still answer `not_your_app`; a read key's write answers `read_only_key`; an expired key
   answers 401; a key whose person lost the admin role answers 403; a key cannot make a key.
2. **The member API.** (Built: `_require_user_session` and the /me routers read a bearer management key through `_person_session_from_request`; a person with no admin role may make one; the session-only list is in tests/test_management_key_coverage.py.) `/me/api/...` routes accept a management key as the person
   (`_require_user_session` resolves a bearer management key to the person). A member with no admin
   role gets headless access to their own Apps, keys, Library and receipts. The origin/CSRF check stays
   session-only, as `_require_user_action_header` already notes.
3. **Coverage guarantee.** (Built: tests/test_management_key_coverage.py.) A test in the style of `tests/test_step_up_coverage.py` lists every
   `/admin/api` and `/me/api` route the app serves and fails when a route neither accepts a management
   key nor is listed as session-only with a reason (today: `/setup/first-app`, the sign-in and logout
   routes, the two mint routes). This turns "everything by API key" into a CI fact.
4. **Dashboard.** Account → Management keys: name, access (Manage / Read only), expiry, shown-once
   secret, list with last used, revoke. The owner sees everyone's management keys on Keys and can
   revoke any.

## Expect it to work because

The authenticator already resolves a control-plane credential to an actor without looking at the key
format, and every admin permission check reads only `actor_kind`, `audit_actor_id` and `roles`.
A `subject_kind = "user"` row therefore yields the same actor as that person's browser session,
minus `session_id` and `authenticated_at`. The likeliest-wrong assumption is that some route treats
"actor_kind user" as "browser session" and breaks on a missing session. Checked on 2026-12-18: the code
that branches on the session reads `auth_method` (`admin_api.py:1324` origin check, `provider_admin.py:1388`,
`proxy.py` step-up, `/setup/first-app`, logout), and each of those either skips keys on purpose or is
session-only by design. Writers pass `session=actor.browser_session`, which is `None` for any key and
already accepted (admin keys use that path today). Slice 1's acceptance test runs the agent's exact
failing sequence through HTTP, so the claim is proven on the real routes, not by reading.

## Open

- Should existing service-account admin keys keep the power to make admin keys? (Rule 1 leaves them
  as they are.)
- More per-area scopes: only when a real caller needs one. The first was the setup key.
