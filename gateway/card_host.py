"""The card rule joined to this gateway: the plan of the live records, how an engine is emptied, and where the record goes."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from gateway import card_plan, engine_egress, litellm_substrate, service_registry
from gateway.arbitration.store import ArbitrationStore, default_path
from gateway.card_memory import CardMemory
from gateway.card_rules import DEFAULT_JOB_WAIT_S, DEFAULT_WAIT_S, RELEASE_TIMEOUT_S, CardRules
from gateway.engine_contract_view import residency_config
from gateway.engine_protocol import reviewed

LOG = logging.getLogger(__name__)
_RECORD_BUSY_TIMEOUT_S = 5.0


class CardHost:
    """``owners`` answers the processes of each service. ``release_declared`` sends the unload a record declares, as
    ``idle_release.release_engine`` does. ``release_graph`` empties the engine of one graph family when it has no work.
    ``stored`` answers the stored service records: how the model router reaches a service is said only there."""

    def __init__(
        self, *, owners: Callable[[], Mapping[str, set[int]]], release_declared: Callable[[str], Awaitable[Any]],
        release_graph: Callable[[str], Awaitable[Any]], begin_unload: Callable[[str], bool],
        stored: Callable[[], Mapping[str, Any]],
        enabled: Callable[[], bool] = lambda: False, only: Callable[[], Sequence[str] | None] = lambda: None,
        wait_s: Callable[[], float] = lambda: DEFAULT_WAIT_S,
        job_wait_s: Callable[[], float] = lambda: DEFAULT_JOB_WAIT_S,
    ) -> None:
        self._release_declared, self._release_graph, self._begin_unload = release_declared, release_graph, begin_unload
        self._stored = stored
        self._services: Mapping[str, Any] = {}
        self._graph: Mapping[str, str] = {}
        self.rules = CardRules(read=CardMemory(owners).read, release=self._release, queue_is_empty=self._queue_is_empty,
                               record=self._keep, enabled=enabled, only=only, wait_s=wait_s, job_wait_s=job_wait_s,
                               tidy=engine_egress.settle_dropped)

    def adopt(self, services: Mapping[str, Any], graph: Mapping[str, str]) -> None:
        """Follow these records. ``graph`` is the graph family that each graph service answers for. Records that cannot be
        read leave the plan as it was: a mistake in one of them never stops the gateway."""
        try:
            stored = self._stored()
            plan = card_plan.build(services, releasable=graph, direct=lambda service_id, record: litellm_substrate.reaches_engine_directly(
                service_id, stored.get(service_id) or record))
        except Exception:  # noqa: BLE001 - reported; the last good plan stays
            LOG.exception("the plan of the graphics cards could not be read from the records; the last one stays")
            return
        self._services, self._graph = services, graph
        self.rules.install(plan)

    async def release_service(self, service_id: str) -> bool:
        """Ask the engine of a service for its card memory. False when it stands on no known card or cannot give it back."""
        plan = self.rules.plan
        engine_id = plan.by_service.get(service_id)
        if engine_id is None or not plan.engines[engine_id].can_unload:
            return False
        async with asyncio.timeout(RELEASE_TIMEOUT_S):
            return await self._release(engine_id)

    async def _release(self, engine_id: str) -> bool:
        for service_id in self.rules.plan.engines[engine_id].services:
            unload = residency_config(self._services.get(service_id) or {}).get("unload")
            if isinstance(unload, Mapping) and unload.get("op"):
                return await self._release_declared(service_id) is True
            if service_id in self._graph:
                if not self._begin_unload(service_id):
                    return False
                try:
                    return await self._release_graph(self._graph[service_id]) is True
                finally:
                    engine_egress.end_unload(service_id)
        return False

    async def _queue_is_empty(self, engine_id: str) -> bool:
        for service_id in self.rules.plan.engines[engine_id].services:
            record = self._services.get(service_id) or {}
            queue = reviewed.card_use(record).get("queue")
            if queue:
                return await _lists_are_empty(service_registry.engine_base_address(record).rstrip("/") + queue["path"], queue["lists"])
        return False

    @staticmethod
    def _keep(record: dict[str, Any]) -> None:
        store = ArbitrationStore(default_path(), busy_timeout_s=_RECORD_BUSY_TIMEOUT_S)
        try:
            store.record_cards(record, now=time.time())
        finally:
            store.close()


async def _lists_are_empty(url: str, lists: Sequence[str]) -> bool:
    async with engine_egress.async_client(follow_redirects=False, trust_env=False, timeout=5.0) as client:
        # Marked as a probe: this look is not work, so it never stands in the way of emptying the engine.
        response = await client.get(url, extensions=engine_egress.probe())
    answer = response.json() if response.status_code == 200 else None
    return isinstance(answer, Mapping) and all(answer.get(name) == [] for name in lists)
