# Agents and everyday care

An agent connects over MCP, reads what the gateway offers, asks something, looks at its own old requests and reports a problem. The owner reads that report, answers it, gives an app another name and changes the name and look of the gateway.

## Sub-features

- MCP: the handshake, the tools with title, description and inputs, the same list on the public discovery page, the media list with one entry in full, and a helpful answer to a wrong call.
- One short chat with its record: the same request in the MCP tool, in the app's own address and in the owner's list.
- A problem report: what the agent sent is what the owner reads. A wrong status is refused and changes nothing. The owner's answer is kept.
- A new name for an app shows on its next request. A new gateway name and look show on the public discovery page. A wrong look is refused and changes nothing.

## How to get to it (user POV)

An agent: `/mcp` with an App key. A program: `/gateway/v1/requests`, `/gateway/v1/receipts/ID`. The owner: Apps, Problem reports and Settings in the console.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py agents-and-everyday-care --evidence-dir artifacts/verify-azizam
```

A red line names the first place where the answers differ, with both values.

## Gotchas and limits

- The journey uses the console's addresses, not its pages. [Work in the browser](work-in-the-browser.md) opens the pages.
- Making media through MCP is not covered here: [Media jobs](media-jobs-from-request-to-file.md) covers the same work over HTTP.
- `rename_app` over MCP needs a person's sign-in from an outside agent. Categories, Providers and Workflows are not changed here.
