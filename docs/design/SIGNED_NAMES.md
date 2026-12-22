# A shared app can say who made something

When several people use one app, such as Open WebUI, the app has one key. The gateway knows the app but not the
person, so a picture made there is in no one's Library. With this feature the owner can let one app name the person.
The picture then appears in that person's Library, and in no one else's.

Status: built, 2026-12-22. `gateway/signed_names.py` holds the rule.

## What changes for people

- The owner opens **Apps & keys**, opens a service app's menu and picks **Creations in each person's
  Library**. The gateway shows the settings to copy into that app, with a new secret, once.
- From then on, a picture, sound or video that a signed-in person makes in that app is in their own Library. They can share it, reuse it or delete it, like anything they made here.
- Nothing else changes. The app keeps its own plan and limits. Its words are not saved. Its requests stay the app's
  requests in History and Usage. Older creations stay as they are, because nothing recorded who made them.

## How the name arrives

Open WebUI (0.9.6 and later) can send one header with each request to a model, picture, sound or video service. It is
a JWT, signed with HS256 and a secret that only the two programs share. It holds the user's id, email, name and role,
the issuer `open-webui`, and an expiry 5 minutes later.

Only this signed form is accepted. The plain `X-OpenWebUI-User-*` headers are ignored: a holder of the app's key
could write any name there.

The header name, issuer, email claim, algorithm, longest lifetime and the settings to copy are one row of
`registry/signed_names.yml`. Another program that signs a JWT needs a row, not code.

## The rule

A request has a **named person** only when all of these hold:

1. its key belongs to a service app (`auth_kind` is `service_key`);
2. the owner turned the setting on for that app;
3. the signature is right for that app's own secret, with the row's algorithm and issuer;
4. the request holds one such header of at most 4,096 characters, and the token has a start and an end time, has
   started, has not ended (60 seconds of clock difference allowed), and does not live longer than the row allows;
5. its email, without regard to capitals, belongs to exactly one person here who may use the gateway.

If one of them fails, the request runs as it does today and its files are in no one's Library. A wrong name never
stops a picture, and the answer to the app does not say whether an email exists here.

## What the name is used for

One thing: the maker written beside a finished file (`maker_person_ids`). `RuntimeIdentity.named_person_id` is a new
field. `person_id` stays empty for a service key, and `Viewer` still refuses a person for one. So the name gives the
request no read right, no plan, no saved words, no history and no ownership of the job or receipt.

| Reader | Before | After |
| --- | --- | --- |
| The named person, signed in | not in their Library | read, share, delete: it is their own creation |
| Another person, or the owner | nothing | nothing |
| The app, with its key | its files, by owner key | the same |
| A signed link | the file | the same |

The receipt stays the app's. The Library item therefore gives the person no receipt number, which they could not open;
it still names the app.

The person can delete the file. The app then gets "not found" for it, as with any deleted file.

## Secret

The gateway makes the secret (32 random bytes). It is kept in the encrypted secret store under
`app-signed-names:<app id>` and shown once. Turning the setting on again makes a new secret. Turning it off
deletes it. Only the owner may do either. Turning it on asks for a recent sign-in.
The header is a credential: it is never passed to an engine or a provider, written to a log, or kept in History.

## Risks we accept

- **The app is trusted about emails.** An administrator of the app can change a user's email and so put a file in
  someone's Library. They cannot read anything there. The setting's text says this.
- **A captured token works until it expires**, but only together with the app's key. There is no audience claim to
  check: Open WebUI sends none. Each app has its own secret, so a token is good for one app only.
- **Two people who make the same bytes** are both recorded, and the present rule for several makers applies.

## Expect it to work because

Open WebUI 0.14.3's own code sends the header on picture, video and sound requests and on their status polls. The
Library already lists a file by its recorded maker first. An app reads its files by owner key
(`_asset_access_allowed`), which does not look at makers. A job that runs later keeps the name with its stored caller. The likeliest wrong assumption was that a maker on the file
would lock the app out of it; reading that function settled it, and a test holds it.

## Tests

- One table over the rule: each of the five conditions broken alone gives no named person; all five give one.
- The plain headers, `alg: none`, another algorithm, and another app's secret give no named person.
- A picture made with a good name: in that person's Library, not in another's or the owner's; the app still reads it.
- The same request keeps `person_id` empty, saves no words, and makes a job and receipt with no person.
- The header is absent from the request sent to the engine, from logs and from kept requests.
