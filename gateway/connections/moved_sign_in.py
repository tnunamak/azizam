"""A sign-in another program made, moved to this gateway once. From then on the gateway alone renews it.

Refresh tokens rotate: if two programs renew one sign-in, the provider ends it for both. So the program that made the
sign-in must forget it when it is moved. The gateway cannot make such a sign-in itself, so a kind that uses this
mechanism is offered only while it is connected.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from gateway import subscription_store
from gateway.connections.oauth_pkce import OAuthPkceMechanism
from gateway.provider_connections import CONNECT_MECHANISMS, ConnectionContext, ConnectionFacts, Credential, SubscriptionError


def token_claims(token: str) -> Mapping[str, Any]:
    """What an access token says about itself, not verified: the provider that issued it checks it, and the gateway
    reads only its end and the account it names. Empty when it is not such a token."""
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}
    return claims if isinstance(claims, Mapping) else {}


class MovedSignIn(OAuthPkceMechanism):
    offered = False  # nothing to start here: a kind that is not connected is not listed

    async def start(self, ctx: ConnectionContext, attempt: Any) -> Any:
        raise SubscriptionError(409, "sign_in_made_elsewhere",
                                f"The {ctx.kind.display_name} sign-in is made in another program and moved here once.")

    async def finish(self, ctx: ConnectionContext, attempt: Any, values: Any) -> ConnectionFacts:
        kind = ctx.kind
        if attempt.operation != "import":
            await self.start(ctx, attempt)
        tokens = [values.get(key) for key in ("access_token", "refresh_token")]
        if values.get("client_id") != kind.oauth["client_id"] or not all(isinstance(token, str) and token for token in tokens):
            raise SubscriptionError(400, "import_invalid", "That record is not a usable sign-in record for this kind.")
        existing = await asyncio.to_thread(ctx.store.connection, kind.id)
        if existing is not None and existing["status"] == subscription_store.CONNECTED:
            raise SubscriptionError(409, "already_connected", "A plan is already connected. Disconnect it before importing another.")
        claims = token_claims(tokens[0])
        text = {key: value if isinstance(value, str) else None for key, value in claims.items()}
        return ConnectionFacts(
            metadata={"client_id": str(kind.oauth["client_id"]), "host_id": kind.id, "scopes": [],
                      "email": text.get("email"), "subject": text.get("sub")},
            credential=Credential("bearer", tokens[0]), origin=kind.upstream_origin,
            secret_state=self._token_set(ctx, dict(zip(("access_token", "refresh_token"), tokens)), now=ctx.clock()))

    def _token_set(self, ctx: ConnectionContext, body: Mapping[str, Any], *, now: float,
                   previous: Mapping[str, Any] | None = None) -> dict[str, Any]:
        tokens = super()._token_set(ctx, body, now=now, previous=previous)
        ends = token_claims(tokens["access_token"]).get("exp")
        known = isinstance(ends, (int, float)) and math.isfinite(ends)
        return {**tokens, "expires_at": int(ends)} if known else tokens

    def validate(self, row: Mapping[str, Any], *, source: Any) -> None:
        oauth = row.get("oauth")
        if not isinstance(oauth, Mapping) or not oauth.get("client_id"):
            raise ValueError(f"{source}: oauth needs client_id")
        for key in ("token_url", "discovery_url", "issuer"):
            if urlsplit(str(oauth.get(key))).scheme != "https":
                raise ValueError(f"{source}: oauth.{key} must be an https address")


CONNECT_MECHANISMS["oauth-moved"] = MovedSignIn()
