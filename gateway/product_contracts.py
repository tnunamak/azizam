"""Portable product response contracts, also used to generate browser types.

These describe caller-visible data. They do not import the running gateway or
its stores; generation and contract validation need no instance credentials.
"""
import json
import re
from pathlib import Path
from typing import Literal
from typing_extensions import NotRequired, TypedDict

_MODEL_SCHEMA_PATH = Path(__file__).resolve().parents[1] / "registry/defaults/models.schema.json"


def load_model_metadata_vocabularies(
    path: str | Path = _MODEL_SCHEMA_PATH,
) -> dict[str, tuple[str, ...]]:
    """Read the published model enums once, preserving their declared order."""
    path = Path(path)
    try:
        with path.open(encoding="utf-8") as schema_file:
            model_schema = json.load(schema_file)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc}") from exc
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"{path}: cannot read model metadata schema: {exc}") from exc

    def _metadata_enum(*keys: str) -> tuple[str, ...]:
        location = ("additionalProperties", "properties", "model_metadata", "properties", *keys, "enum")
        value = model_schema
        try:
            for key in location:
                value = value[key]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"{path}: Missing model metadata schema enum: {'.'.join(location)}") from exc
        if not isinstance(value, list) or not value or any(
            not isinstance(item, str) or not item for item in value
        ):
            raise ValueError(
                f"{path}: Model metadata schema enum {'.'.join(location)} "
                "must be a non-empty array of non-empty strings"
            )
        found: list[str] = []
        for item in value:
            if not re.fullmatch(r"[a-z][a-z0-9_-]*", item):
                raise ValueError(f"{path}: {'.'.join(location)}: invalid vocabulary word: {item!r}")
            if item in found:
                raise ValueError(f"{path}: {'.'.join(location)}: duplicate vocabulary word: {item!r}")
            found.append(item)
        return tuple(found)

    return {
        "types": _metadata_enum("type"),
        "input_modalities": _metadata_enum("input_modalities", "items"),
        "output_modalities": _metadata_enum("output_modalities", "items"),
        "tags": _metadata_enum("tags", "items"),
    }


_MODEL_METADATA_VOCABULARIES = load_model_metadata_vocabularies()


AvailabilityStatus = Literal["ready", "idle", "starting", "busy", "degraded", "unknown", "unavailable"]
# An icon key names a capability id from registry/capability_words.yml; the set grows with the rows.
CapabilityIconKey = str
SetupEvent = Literal["settings_copied", "external_client_confirmed", "receipt_viewed"]
# The same metadata vocabulary operators validate in registry/defaults/models.schema.json.
ModelType = Literal[_MODEL_METADATA_VOCABULARIES["types"]]
InputModality = Literal[_MODEL_METADATA_VOCABULARIES["input_modalities"]]
OutputModality = Literal[_MODEL_METADATA_VOCABULARIES["output_modalities"]]
ModelTag = Literal[_MODEL_METADATA_VOCABULARIES["tags"]]


class AvailabilityEvidence(TypedDict, total=False):
    source: str
    # When the check or request behind this evidence happened (a failed check
    # is observed at its attempt time). Absent when nothing was checked.
    observed_at_s: float
    last_attempt_at_s: float
    # Latest known success of this source; absent when none is known.
    last_success_at_s: float
    receipt_status: str
    kind: str


class Availability(TypedDict):
    available: bool
    status: AvailabilityStatus
    reason: NotRequired[str]
    reason_code: NotRequired[str]
    measured: bool
    enabled: bool
    configured: bool
    up: bool | None
    idle_startable: bool
    evidence: AvailabilityEvidence
    # The owner's sentence for everyone while a mode keeps it out of use: why, and since when.
    message: NotRequired[str]
    # The planned end of a pause (ISO 8601, UTC), when it is known.
    resumes_at: NotRequired[str]


class CatalogAvailability(TypedDict):
    available: bool
    status: AvailabilityStatus
    reason: NotRequired[str]
    reason_code: NotRequired[str]
    measured: bool
    enabled: NotRequired[bool]
    configured: NotRequired[bool]
    up: NotRequired[bool | None]
    idle_startable: NotRequired[bool]
    evidence: NotRequired[AvailabilityEvidence]
    message: NotRequired[str]
    resumes_at: NotRequired[str]


class CapabilitySummary(TypedDict):
    capability_title: NotRequired[str]
    icon_key: NotRequired[CapabilityIconKey]
    recommended_model: NotRequired[str]
    use_names: NotRequired[list[str]]
    summary: NotRequired[str]
    secondary_profile: NotRequired[bool]
    title: NotRequired[str]
    capability: NotRequired[str]
    use_name: NotRequired[str]
    intent: str
    input_modalities: list[str]
    output_modalities: list[str]
    execution: str
    streaming: bool
    exposure: str
    trust_tier: str
    resource_tier: str
    tags: list[str]
    available: bool
    caveats: list[str]
    availability: Availability
    model: NotRequired[str]
    workflow: NotRequired[str]
    backend_kind: NotRequired[str]
    cost_class: NotRequired[str]
    engine: NotRequired[str]
    latency_class: NotRequired[str]
    calibrated: NotRequired[bool]
    reason: NotRequired[str]
    limits: NotRequired[dict[str, object]]


class CapabilitiesResponse(TypedDict):
    schema_version: Literal[1]
    audience: str
    capabilities: list[CapabilitySummary]


class CostHint(TypedDict):
    # free: a local model, no charge. paid: a remote model. unknown: the gateway cannot tell.
    kind: Literal["free", "paid", "unknown"]
    # A USD amount only when the service declares one; null is "no amount", never zero.
    price_usd: float | None


class RequiredMediaInput(TypedDict):
    name: str
    label: str
    modality: str
    accepts: list[str]


class HomeCapability(CapabilitySummary):
    capability: str
    status: AvailabilityStatus
    reason_code: str
    # Seconds a run usually takes, from catalog data; null when no data says.
    typical_seconds: float | None
    cost_hint: CostHint
    # The input modalities a request must carry, a subset of input_modalities (the rest are optional). From the
    # workflow manifest's required inputs when there is one; else text if it takes text, else all it takes.
    required_input_modalities: list[str]
    # One entry per required settable asset, in manifest order. Omitted without a manifest.
    required_media_inputs: NotRequired[list[RequiredMediaInput]]
    # The word on the button that starts a run: the workflow's own, else read from what it takes and makes.
    action_label: str
    # The hint in the empty box where a person types what they want; null lets the product show its plain default.
    prompt_hint: str | None
    # What a person calls a file of each non-text input modality: {"image": "picture", "audio": "recording"}.
    input_words: dict[str, str]
    # The input modalities a person can also supply by recording on the spot, as the capability declares.
    recordable_input_modalities: list[str]


class HomeChat(TypedDict):
    request_id: str
    record_id: str
    created_at: int
    # The first user message, cut to 80 characters, read when the list is read; never stored.
    title: str


class StatusSummary(TypedDict):
    state: AvailabilityStatus
    reason_code: str
    affected_capability_ids: list[str]
    resumes_at: NotRequired[str]
    counts: dict[str, int]


class HomeReceiptSource(TypedDict):
    label: str
    kind: NotRequired[str | None]
    app_id: NotRequired[str | None]
    client_hint: NotRequired[str | None]


class HomeReceipt(TypedDict):
    request_id: str
    intent: NotRequired[str | None]
    path: NotRequired[str | None]
    requested_model: NotRequired[str | None]
    status: NotRequired[str | None]
    elapsed_ms: NotRequired[float | None]
    latency_ms: NotRequired[float | None]
    _stored_at: NotRequired[float | None]
    accepted_at_ms: NotRequired[float | None]
    source_label: NotRequired[str | None]
    source: NotRequired[HomeReceiptSource]


class PlanSpend(TypedDict):
    period: Literal["daily", "monthly"]
    # daily: the rolling last 24 hours; monthly: the UTC calendar month.
    window: Literal["rolling_24h", "calendar_month_utc"]
    # Decimal USD string; null when the spend is not known (never 0).
    spent_usd: str | None
    cap_usd: str
    # monthly: start of next UTC month. daily: when the oldest counted charge
    # leaves the window; null when nothing is counted or spend is unknown.
    resets_at: int | None
    unknown_reason: NotRequired[Literal["ledger_unavailable", "needs_reconciliation"]]


class GatewayFacts(TypedDict):
    # Display name of the gateway owner; null when the owner has none.
    owner_name: str | None


class HomeProjection(TypedDict):
    # NotRequired: older gateways omit these.
    gateway: NotRequired[GatewayFacts]
    # False when the signed-in person has no access plan: they cannot generate.
    has_access_plan: bool
    # The member's own spending against their plan's caps (their total across
    # every App they answer for); null when they have no plan.
    plan_spend: NotRequired[list[PlanSpend] | None]
    csrf_token: str
    public_base_url: str
    api_base_url: str
    capabilities: list[HomeCapability]
    status: StatusSummary
    receipts: list[HomeReceipt]
    # The person's own kept chats, newest first. Empty when history kept none.
    recent_chats: list[HomeChat]
    # The media kinds Home names on a tile while a request that makes them runs (registry/asset_kinds.yml, ``making``).
    media_output_kinds: list[str]


class SetupObservation(TypedDict):
    recorded: bool
    source: str
    observed_at_s: NotRequired[float | None]


class SetupEvidence(TypedDict):
    gateway_request: SetupObservation
    settings_copied: SetupObservation
    external_client_confirmed: SetupObservation
    receipt_viewed: SetupObservation
    observed_external_client: NotRequired[SetupObservation]
    checklist_dismissed: NotRequired[SetupObservation]


class SetupStep(TypedDict):
    id: str
    done: bool
    optional: bool
    reason: str
    href: str


class SetupProgress(TypedDict):
    complete: bool
    dismissed: NotRequired[bool]
    steps: list[SetupStep]
    evidence: SetupEvidence


class SetupEvidenceRequest(TypedDict):
    event: SetupEvent
    app_id: NotRequired[str]
    request_id: NotRequired[str]


class SetupEvidenceResponse(TypedDict):
    event: SetupEvent
    recorded: Literal[True]
    source: Literal["user_confirmation"]


class MemberStatusAvailability(TypedDict):
    evidence: AvailabilityEvidence
    message: NotRequired[str]
    resumes_at: NotRequired[str]


class MemberStatusCapability(TypedDict):
    capability_title: NotRequired[str]
    icon_key: NotRequired[CapabilityIconKey]
    recommended_model: NotRequired[str]
    use_names: NotRequired[list[str]]
    summary: NotRequired[str]
    secondary_profile: NotRequired[bool]
    title: NotRequired[str]
    use_name: NotRequired[str]
    capability: str
    intent: str
    model: str | None
    workflow: str | None
    status: AvailabilityStatus
    available: bool
    reason_code: str
    measured: bool
    observed_at_s: NotRequired[float | None]
    # NotRequired: older gateways omit it.
    availability: NotRequired[MemberStatusAvailability]


class MemberStatusReceipt(TypedDict):
    request_id: str
    status: str | None
    intent: str | None
    created_at: float | None
    reason: NotRequired[str]
    href: str


class MemberStatus(TypedDict):
    scope: Literal["member"]
    gateway: NotRequired[GatewayFacts]
    status: StatusSummary
    capabilities: list[MemberStatusCapability]
    receipts: list[MemberStatusReceipt]
    help: str


class CatalogCapability(TypedDict):
    icon_key: NotRequired[CapabilityIconKey]
    capability: str
    intent: str
    label: str
    input_modalities: list[str]
    output_modalities: list[str]
    streaming: bool
    available: bool


class CatalogTiming(TypedDict):
    typical_seconds: float | None
    source: str | None
    sample_count: NotRequired[int]


class CatalogCost(TypedDict):
    kind: Literal["free", "paid", "included", "unknown"]
    price: object
    # The subscription's name when kind is "included" (a plan model: no price per token).
    plan_label: NotRequired[str | None]


class CatalogIO(TypedDict):
    input: list[str]
    output: list[str]


class CatalogExample(TypedDict):
    kind: str
    body: dict[str, object] | None
    files: NotRequired[list[str]]


class CatalogUse(TypedDict):
    model: str
    path: str | None
    curl: str | None
    python: dict[str, str] | None
    javascript: dict[str, str] | None


class CatalogSummary(TypedDict, total=False):
    typical_seconds: float
    cost_label: str
    price: object


class ModelArchitecture(TypedDict):
    input_modalities: list[InputModality]
    output_modalities: list[OutputModality]


class SpeechVoice(TypedDict):
    id: str
    name: str


class SpeechVoiceCatalog(TypedDict):
    voices: list[SpeechVoice]
    default_voice: str | None
    allow_other: bool


class CatalogRow(TypedDict):
    workflow: NotRequired[str | None]
    speech_voices: NotRequired[SpeechVoiceCatalog]
    capability: NotRequired[str]
    recommended: NotRequired[bool]
    capability_title: NotRequired[str]
    icon_key: NotRequired[CapabilityIconKey]
    recommended_model: NotRequired[str]
    use_names: NotRequired[list[str]]
    title: NotRequired[str]
    secondary_profile: NotRequired[bool]
    id: str
    object: Literal["model_catalog.alias", "model_catalog.model"]
    display_name: str
    name: str
    alias: bool
    operations: list[str]
    resolves_to: dict[str, str]
    # Other listed names that reach the same model (an alias, the model it
    # points at, a pinned spelling). Every name is its own row; this links them.
    same_model_as: NotRequired[list[str]]
    description: str | None
    technical_description: NotRequired[str]
    capabilities: list[CatalogCapability]
    provider: str | None
    engine_label: str | None
    locality: Literal["local", "remote", "unknown"]
    cost: CatalogCost
    summary: NotRequired[CatalogSummary]
    timing: CatalogTiming
    availability: CatalogAvailability
    io: CatalogIO
    examples: list[CatalogExample]
    recent_receipts: list[dict[str, object]]
    use: CatalogUse
    # The same values `/v1/models` reports for this id, when it lists the id.
    type: NotRequired[ModelType]
    architecture: NotRequired[ModelArchitecture]
    max_tokens: NotRequired[int]
    tags: NotRequired[list[ModelTag]]
    reasoning_efforts: NotRequired[list[str]]


class CatalogCounts(TypedDict):
    aliases: int
    models: int
    capabilities: int


class CapabilityChoice(TypedDict):
    id: str
    label: str
    standalone: NotRequired[bool]


class CapabilityPresentation(TypedDict):
    tabs: dict[str, str]
    category_choices: list[CapabilityChoice]
    text_image_intents: list[str]
    text_image_task: str
    query_tabs: NotRequired[dict[str, str]]
    kind_capabilities: NotRequired[dict[str, list[str]]]


class CatalogJobFile(TypedDict):
    name: str
    accepts: list[str]
    required: bool


class CatalogJobModel(TypedDict):
    id: str
    name: NotRequired[str]


class CatalogJobWords(TypedDict):
    action: NotRequired[str]
    help: NotRequired[str]
    choice: NotRequired[str]
    running: NotRequired[str]


class CatalogJob(TypedDict):
    """A job an engine declares, as Try and the Library offer it."""
    id: str
    label: str
    words: CatalogJobWords
    models: list[CatalogJobModel]
    files: list[CatalogJobFile]


class ModelsCatalog(TypedDict):
    schema_version: Literal[1]
    object: Literal["models.catalog"]
    aliases: list[CatalogRow]
    models: list[CatalogRow]
    counts: CatalogCounts
    capability_presentations: NotRequired[CapabilityPresentation]
    # Only in the catalog Try asks for (?for=try).
    jobs: NotRequired[list[CatalogJob]]
