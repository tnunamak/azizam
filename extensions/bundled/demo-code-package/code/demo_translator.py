"""Fixture translator code for extension package validation tests."""


def request_to_canonical(body: dict) -> dict:
    messages = body.get("messages", [])
    return {"model": body.get("model", "default"), "messages": list(messages) if isinstance(messages, list) else messages}


def response_from_canonical(body: dict) -> dict:
    return {"response": body}
