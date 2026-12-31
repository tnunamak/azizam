"""The reviewed wire shapes of the OpenAI-compatible image, audio and video routes and the image jobs route.

A row in ``registry/protocol_frontends.yml`` names one of these by ``shape`` and says which workflows it selects and
whether it answers in one call (``sync``) or as a job (``job``). The shape reads its wire into a ``RunRequest`` and
renders the core's answer in its own vocabulary. It never decides which workflow runs by an intent or a model name."""

from __future__ import annotations

import asyncio
import base64
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, ClassVar

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

import json

from gateway import client_errors, engine_unavailable, image_extensions, image_output, provenance
from gateway.image_size import SIZE_REFUSAL, dimension_problem, read_size
from gateway.frontend_shapes import _wire
from gateway.frontend_shapes._base import TERMINAL, Shape, coerce, job_object
from gateway.frontend_shapes.video_views import VideoViews
from gateway.workflow_runtime_types import (
    CallerContext,
    JobService,
    RunRefused,
    MediaRef,
    ResultRef,
    RunJobView,
    WorkflowEntry,
)

ANSWER_FORMS = ("b64_json", "url")
Variant = Callable[[str, str], "str | None"]      # (``edit_of`` | ``inpaint_of``, model name) -> the workflow declaring it
AssetUrl = Callable[[ResultRef, CallerContext], str]
# The deployment's default workflow for a wire, by shape id: installed at start by the main module from its
# configuration (a shape holds no deployment setting). A shape with no entry has no default.
DEFAULT_WORKFLOWS: dict[str, Callable[[], str | None]] = {}
# Inputs a wire sets itself, by shape id: installed by the main module from configuration. Only a declared input is set.
FIXED_INPUTS: dict[str, Callable[[], Mapping[str, Any]]] = {}
# The deployment's signed links to a stored picture, by use: "link" is the item's ``url``, "asset" its ``asset_url``. Installed
# at start by the main module (they sign for the request's host).
ASSET_URLS: dict[str, Callable[[ResultRef, Any], str]] = {}
# The deployment's own job document ("job": job id -> mapping or None), which the image jobs wire answers with as its clients saw it.
JOB_DOCUMENT: dict[str, Callable[[str], Mapping[str, Any] | None]] = {}
REQUEST_KEY = "request"         # where ``to_response`` hands the request to ``render_success`` in the answer mapping
MAX_IMAGES = 10                 # the public range of ``n``: one request returns at most this many pictures
_SIZE = re.compile(r"^(\d{1,5})x(\d{1,5})$")


class OpenAIImagesJson(Shape):
    """``POST`` a JSON body with a prompt; the answer is ``{"created", "data": [...]}``, one item per image."""

    shape_id = "openai.images.json"
    files = "none"
    not_object_text = "Request body must be a JSON object"
    output_prefix = "image/"
    timeout_code = "image_generation_timeout"
    wire_codes = frozenset({timeout_code, "image_client_disconnected", engine_unavailable.CODE})
    null_keyed_codes = frozenset({"upload_failed", "mask_upload_failed", "upstream_refused", "upstream_out_of_memory"})
    failure_fields = ("queue_position",)
    answer_forms = frozenset(ANSWER_FORMS)
    answer_field = "response_format"
    # Wire fields that shape the picture or its encoding, not the workflow's inputs: the answer's encoding and size are
    # read from the wire request when it is rendered.
    transport_fields = Shape.transport_fields | frozenset({
        "size", "n", "quality", "background", "output_format", "output_compression", "style", "moderation",
        "partial_images", "stream", "extensions"})

    def __init__(self, *, wait_s: float | None = None, asset_url: AssetUrl | None = None) -> None:
        super().__init__(wait_s=wait_s)
        self.asset_url = asset_url

    def default_target(self) -> str | None:
        resolver = DEFAULT_WORKFLOWS.get(self.shape_id)
        return resolver() if resolver is not None else None

    def front(self, fields: Mapping[str, Any]) -> Response | None:
        """Hook: the first checks of the wire, in the order its clients met them, and the inputs they accept."""
        _wire.note("model")
        _wire.note("size")
        return None

    def precheck(self, fields: Mapping[str, Any], uploads: Sequence[tuple[str, Any]]) -> Response | None:
        if not fields.get("prompt"):
            _wire.note("prompt", rejected="missing")
            return _wire.error_response(400, "prompt is required")
        _wire.note("prompt")
        return None

    def no_such_model(self, target: str) -> Response | None:
        return _wire.error_response(404, f"Model '{target}' is not available for image generation.", code="model_not_found",
                                    param="model")

    def dimensions(self, text: Any) -> tuple[int, int] | None:
        """The picture size this request asks for. None when it asks for none (absent, or ``auto``): the workflow's declared size
        is made, as the generation route makes it. A text that is not a size is 1024 square, as this wire always read it."""
        size = read_size(text)
        if size is None:
            return None
        return size if isinstance(size, tuple) else (1024, 1024)

    def postcheck(self, entry: WorkflowEntry, fields: Mapping[str, Any], uploads: Sequence[tuple[str, Any]]) -> Response | None:
        # Refuse before staging assets or making a RunRequest/job, with the
        # limits from the workflow chosen by this wire.
        dims = self.dimensions(fields.get("size"))
        if dims is None:
            block = fields.get("extensions")
            ext = block.get(image_extensions.WORKFLOW_EXTENSION_NAMESPACE) if isinstance(block, Mapping) else None
            dims = tuple(coerce(entry, name, ext[name]) if isinstance(ext, Mapping) and name in ext else None
                         for name in ("width", "height"))
        problem = dimension_problem(entry.contract, *dims)
        if problem is not None:
            _wire.note("size", rejected="invalid_dimensions")
            return _wire.error_response(400, problem, param="size", code="invalid_value")
        return None

    def fill_inputs(self, entry: WorkflowEntry, inputs: dict[str, Any], wire: Mapping[str, Any]) -> dict[str, Any]:
        extensions = wire.get("extensions")
        block = extensions.get(image_extensions.WORKFLOW_EXTENSION_NAMESPACE) if isinstance(extensions, Mapping) else None
        if isinstance(block, Mapping):
            inputs.update({str(name): coerce(entry, str(name), value) for name, value in block.items()
                           if name not in provenance.RESERVED_GATEWAY_CONTROLS})
        dimensions = self.dimensions(wire.get("size"))
        if dimensions is not None and _wire.declared(entry, "width") and _wire.declared(entry, "height"):
            inputs["width"], inputs["height"] = dimensions
        fixed = FIXED_INPUTS.get(self.shape_id)
        for name, value in (fixed().items() if fixed is not None else ()):
            if _wire.declared(entry, name):
                inputs[name] = value
        return inputs

    async def prepare_uploads(self, entry: WorkflowEntry, uploads: list[tuple[str, Any]], request: Request, fields: dict[str, Any]
                              ) -> list[tuple[str, Any]] | Response:
        """A request that names no size is made at the size its workflow declares, and the answer says that size. The answer is
        read before the workflow is known, so the size is filled in here, once it is (the multipart wire does the same)."""
        if self.dimensions(fields.get("size")) is None and _wire.declared(entry, "width") and _wire.declared(entry, "height"):
            width, height = declared_dimensions(entry)
            fields["size"] = f"{width}x{height}"
            answer = getattr(request.state, "answer_form", None)
            if isinstance(answer, dict):
                answer["size"] = fields["size"]
        return uploads

    # The top-level wire fields this route accepts; any other is refused (a workflow's own inputs go under ``extensions``).
    standard_fields: ClassVar[frozenset[str]] = image_extensions.STANDARD_IMAGE_GENERATE_FIELDS

    # A field the wire does not know is refused when the request is read (False), or taken and refused by the run (True).
    refuses_unknown_at_run: ClassVar[bool] = False

    def read_wire(self, request: Request, fields: dict[str, Any], upload_names: Sequence[str] = ()
                  ) -> tuple[dict[str, Any], dict[str, Any]] | Response:
        """The options that change the picture or its encoding (they reach the adapter and the run's identity), and the
        answer form (how this request wants the pictures shown). Each is checked as the wire always checked it."""
        def refuse(message: str, param: str, code: str | None = None) -> Response:
            return _wire.error_response(400, message, param=param, code=code, null_code=True)

        def sent(name: str) -> bool:
            return fields.get(name) not in (None, "")

        unknown = image_extensions.detect_unknown_top_level_fields({**fields, **dict.fromkeys(upload_names)}, self.standard_fields)
        if unknown and self.refuses_unknown_at_run:
            # The job route took the field at submit and its run refused it: the run fails the job with this refusal.
            name, message = next(iter(unknown.items()))
            request.state.run_refusal = {"status": 400, "code": "unknown_parameter", "category": "invalid_input", "message": message}
            for field_name in unknown:
                fields.pop(field_name, None)
        elif unknown:
            for name, reason in unknown.items():
                _wire.note(name, rejected=reason)
            name, message = next(iter(unknown.items()))
            return _wire.error_response(400, message, param=name, code="unknown_parameter")
        extensions = fields.get("extensions")
        if isinstance(extensions, str):                       # a form field is text
            try:
                extensions = json.loads(extensions)
            except ValueError:
                extensions = None
            if not isinstance(extensions, Mapping):
                return refuse("extensions must be a JSON object string", "extensions", "invalid_json")
            fields["extensions"] = extensions
        block = extensions.get(image_extensions.WORKFLOW_EXTENSION_NAMESPACE) if isinstance(extensions, Mapping) else None
        for control in (provenance.RESERVED_GATEWAY_CONTROLS if isinstance(block, Mapping) else ()):
            if control in block:                             # a gateway control belongs to no workflow: it is checked here
                try:
                    provenance.parse_metadata_mode(block[control])
                except provenance.MetadataModeError as error:
                    return refuse(str(error), f"extensions.{image_extensions.WORKFLOW_EXTENSION_NAMESPACE}.{control}", "invalid_value")

        refused = self.front(fields)
        if refused is not None:
            return refused
        background, problem = image_output.parse_image_background(fields.get("background"))
        if problem:
            _wire.note("background", rejected=problem)
            return refuse(problem, "background", "invalid_value")
        if fields.get("background") is not None:
            _wire.note("background")
        output_format, problem = image_output.parse_output_format(fields.get("output_format"))
        if problem:
            _wire.note("output_format", rejected=problem)
            return refuse(problem, "output_format", "invalid_value")
        if sent("output_format"):
            _wire.note("output_format")
        conflict = image_output.background_format_conflict(background or "auto", output_format)
        if conflict:
            _wire.note("background", rejected="conflicts_with_output_format")
            return refuse(conflict, "background", "invalid_value")
        compression, problem = image_output.parse_output_compression(fields.get("output_compression"), output_format)
        if problem:
            _wire.note("output_compression", rejected=problem)
            return refuse(problem, "output_compression", "invalid_value")
        if sent("output_compression"):
            _wire.note("output_compression")
        quality, problem = image_output.parse_quality(fields.get("quality"))
        if problem:
            _wire.note("quality", rejected=problem)
            return refuse(problem, "quality", "invalid_value")
        if sent("quality"):
            _wire.note("quality")
        count = 1 if fields.get("n") is None else fields["n"]  # null is "not set", as OpenAI reads it
        if isinstance(count, str) and count.strip().lstrip("+-").isdigit():     # a form field is text
            count = int(count)
        if isinstance(count, bool) or not isinstance(count, int):
            _wire.note("n", rejected="not_integer")
            return refuse("n must be an integer", "n")
        if not 1 <= count <= MAX_IMAGES:
            _wire.note("n", rejected="out_of_range")
            return refuse(f"n must be between 1 and {MAX_IMAGES}", "n")
        _wire.note("n")
        form = fields.get("response_format") or None
        if form is not None and form not in ANSWER_FORMS:
            _wire.note("response_format", rejected="unsupported_value")
            return _wire.error_response(400, "response_format must be 'b64_json' or 'url'")
        _wire.note("response_format")
        options: dict[str, Any] = {}
        for name, value in (("n", count), ("quality", quality), ("output_format", output_format), ("output_compression", compression),
                            ("background", background)):
            if sent(name):
                options[name] = value
        return options, {"response_format": form, **self.echo(fields, output_format, quality, background)}

    def echo(self, fields: Mapping[str, Any], output_format: str, quality: str, background: str | None) -> dict[str, Any]:
        """What the answer repeats of the request: the output format, the quality unless it is ``auto``, the background when the
        request settles it (a format with no alpha channel settles it as opaque), and the size the run used, with the note
        when that is not the size the caller wrote."""
        echo: dict[str, Any] = {"output_format": output_format}
        if quality != "auto":
            echo["quality"] = quality
        if background in ("transparent", "opaque"):
            echo["background"] = background
        elif output_format == "jpeg":
            echo["background"] = "opaque"
        size = self.dimensions(fields.get("size"))
        if size is not None:
            effective = f"{size[0]}x{size[1]}"
            echo["size"] = effective
            requested = str(fields.get("size") or "").strip()
            if requested and requested != effective:
                echo["size_adjusted"] = f"{requested}->{effective}"
                _wire.fact("image_size_adjustment", {"requested": requested, "effective": effective}, f"size_adjusted:{requested}->{effective}")
        return echo

    async def render_success(self, view: RunJobView, jobs: JobService, caller: CallerContext,
                             answer: Mapping[str, Any] | None = None) -> Response:
        # An explicit form is what this request asked for; one that was not asked for is the URL when the deployment gives
        # this shape a URL renderer, else the bytes.
        request = (answer or {}).get(REQUEST_KEY)
        link = self.asset_url or ((lambda ref, _caller: ASSET_URLS["link"](ref, request)) if request is not None and "link" in ASSET_URLS else None)
        form = (answer or {}).get("response_format") or ("url" if link is not None else "b64_json")
        if form == "url" and link is None:
            return _wire.error_response(400, "response_format 'url' is not available on this route", param="response_format")
        items = []
        for ref in self.media_refs(view):
            item: dict[str, Any] = {"asset_id": ref.asset_id, "media_type": ref.media_type}
            if request is not None and "asset" in ASSET_URLS:
                item["asset_url"] = ASSET_URLS["asset"](ref, request)
            if form == "url":
                item["url"] = link(ref, caller)
            else:
                item["b64_json"] = base64.b64encode(await asyncio.to_thread(self.read, view, ref, jobs, caller)).decode("ascii")
            items.append(item)
        body: dict[str, Any] = {"created": view.created_at_s, "data": items}
        body.update({name: value for name, value in (answer or {}).items() if name in ECHOED})
        return JSONResponse(body)


# The answer fields that repeat the request.
ECHOED = ("output_format", "background", "quality", "size")


MASKING: dict[str, Callable[[bytes, bytes], Any]] = {}    # the deployment's mask reading: "source_alpha": (picture, mask) -> (picture, mode) | Response; "post_composite": (picture, mask) -> mode | Response


PICTURE_SIZE: dict[str, Callable[[bytes], tuple[int, int] | None]] = {}    # the deployment's picture reading: "picture": bytes -> (width, height) | None


async def _peek(upload: Any) -> bytes:
    """A file part's content, left readable."""
    if isinstance(upload, _Bytes):
        return upload.content
    data = await upload.read()
    await upload.seek(0)
    return data


class _Bytes:
    """A file part whose content is already in memory (the picture a mask was folded into)."""

    content_type = "image/png"

    def __init__(self, filename: str | None, content: bytes) -> None:
        self.filename, self._content = filename, content
        self.content = content

    async def read(self, size: int = -1) -> bytes:
        block, self._content = (self._content, b"") if size < 0 else (self._content[:size], self._content[size:])
        return block


IMAGE_PARTS = ("image[]", "image", "images")      # the file parts that carry the pictures to change
MASK_PART = "mask"
SECOND_CHOICE = ".multi_image"                   # DEFAULT_WORKFLOWS key suffix: the default when several pictures arrive


def declared_dimensions(entry: WorkflowEntry) -> tuple[int, int]:
    """The size a picture is made at when its request names none: the width and height its workflow declares, else 1024
    square. The generation route makes the same choice (``_image_route_default_size``)."""
    inputs = entry.contract.get("inputs") or {}
    width = (inputs.get("width") or {}).get("default")
    height = (inputs.get("height") or {}).get("default")
    return (width, height) if isinstance(width, int) and isinstance(height, int) else (1024, 1024)


class OpenAIImagesMultipart(OpenAIImagesJson):
    """The same answer for a multipart request: a picture, and optionally a mask or more pictures, as file parts."""

    shape_id = "openai.images.multipart"
    body = "multipart"
    files = "any"                  # an edit may take several pictures (a workflow with more than one required asset)
    standard_fields = image_extensions.STANDARD_IMAGE_EDIT_FIELDS
    not_object_text = "The request body must be a JSON object"
    size_from_picture: ClassVar[bool] = True   # a request that asks for no size runs, and answers with, the picture's own

    def dimensions(self, text: Any) -> tuple[int, int] | None:
        size = read_size(text)
        return size if isinstance(size, tuple) else None

    def unreadable_form(self) -> Response:
        return client_errors.client_error(400, "invalid_form", error_type="invalid_request_error")

    def front(self, fields: Mapping[str, Any]) -> Response | None:
        if read_size(fields.get("size")) is False:
            _wire.note("size", rejected="invalid_dimensions")
            return _wire.error_response(400, SIZE_REFUSAL, param="size",
                                        code=None, null_code=True)
        _wire.note("model")
        if fields.get("size"):
            _wire.note("size")
        return None

    def precheck(self, fields: Mapping[str, Any], uploads: Sequence[tuple[str, Any]]) -> Response | None:
        names = [name for name, _ in uploads if name in IMAGE_PARTS]
        if not names:
            _wire.note(IMAGE_PARTS[1], rejected="missing")
            return _wire.error_response(400, "image is required")
        _wire.note(IMAGE_PARTS[0] if IMAGE_PARTS[0] in names else IMAGE_PARTS[1])
        return self.check_count(len(names))

    def check_count(self, count: int) -> Response | None:
        return None

    async def prepare_uploads(self, entry: WorkflowEntry, uploads: list[tuple[str, Any]], request: Request, fields: dict[str, Any]
                              ) -> list[tuple[str, Any]] | Response:
        prepared = await self._fold_mask(entry, uploads, request)
        if isinstance(prepared, Response) or not self.size_from_picture or self.dimensions(fields.get("size")) is not None:
            return prepared
        first = next((upload for name, upload in prepared if name in IMAGE_PARTS), None)
        read = PICTURE_SIZE.get("picture")
        found = read(await _peek(first)) if first is not None and read is not None else None
        if found is not None:                   # no size asked for: the run, and the answer, use the picture's own
            fields["size"] = f"{found[0]}x{found[1]}"
            answer = getattr(request.state, "answer_form", None)
            if isinstance(answer, dict):
                answer["size"] = fields["size"]
        return prepared

    async def _fold_mask(self, entry: WorkflowEntry, uploads: list[tuple[str, Any]], request: Request
                         ) -> list[tuple[str, Any]] | Response:
        """A workflow whose binding asks for the mask in the source picture's alpha gets one picture and no mask part."""
        masks = [upload for name, upload in uploads if name == MASK_PART]
        if masks:       # a request with a mask is not asked to make a cutout of the picture
            request.state.run_options = {"masked": True}
        compose = MASKING.get("source_alpha")
        if masks and not any(b.binding.get("mask_to_source_alpha") for b in entry.bindings.values()):
            return await self._check_composite(entry, uploads, masks[0], request)
        if not masks or compose is None or not any(b.binding.get("mask_to_source_alpha") for b in entry.bindings.values()):
            return uploads
        first = next((upload for name, upload in uploads if name in IMAGE_PARTS), None)
        if first is None:
            return uploads
        original = await first.read()
        made = compose(original, await masks[0].read())
        if isinstance(made, Response):
            _wire.note(MASK_PART, rejected="invalid_mask")
            return made
        content, mode = made
        # The folded picture is the run's own input; the Library keeps the picture the caller sent as the result's source.
        kept = _Bytes(first.filename, original)
        kept.content_type = getattr(first, "content_type", None) or kept.content_type
        request.state.source_uploads = [(name, kept) for name, upload in uploads if upload is first]
        answer = getattr(request.state, "answer_form", None)
        if isinstance(answer, dict):
            answer["image_mask"] = "workflow"
            answer["image_mask_source"] = mode
        return [(name, _Bytes(first.filename, content) if upload is first else upload)
                for name, upload in uploads if name != MASK_PART]

    async def _check_composite(self, entry: WorkflowEntry, uploads: list[tuple[str, Any]], mask: Any, request: Request
                               ) -> list[tuple[str, Any]] | Response:
        """A workflow whose binding lists the ``post_composite_mask`` stage keeps the mask as a file of the run; the mask is
        read here so a bad one is refused before any work, and the answer names how it will be applied."""
        check = MASKING.get("post_composite")
        if check is None or not any("post_composite_mask" in (b.binding.get("result_processing") or ()) for b in entry.bindings.values()):
            return uploads
        first = next((upload for name, upload in uploads if name in IMAGE_PARTS), None)
        if first is None:
            return uploads
        mode = check(await _peek(first), await _peek(mask))
        if isinstance(mode, Response):
            _wire.note(MASK_PART, rejected="invalid_mask")
            return mode
        _wire.fact("", mode, "mask_mode:post_composite")
        answer = getattr(request.state, "answer_form", None)
        if isinstance(answer, dict):
            answer["image_mask"] = "post-composite"
            answer["image_mask_source"] = mode
        return uploads

    def refine_target(self, target: str | None, *, named: bool, uploads: Sequence[tuple[str, Any]],
                      exists: Callable[[str], bool], variant: Variant = lambda field, name: None) -> str | None:
        """The edit name a request runs: a name that is no edit workflow reads as the workflow declared its edit variant;
        a mask asks for the mask variant the same way; several pictures with no name ask for the multi-picture default."""
        if not target:
            return target
        count = len([name for name, _ in uploads if name in IMAGE_PARTS])
        masked = any(name == MASK_PART for name, _ in uploads)
        default = DEFAULT_WORKFLOWS.get(self.shape_id)
        multi_default = DEFAULT_WORKFLOWS.get(self.shape_id + SECOND_CHOICE)
        multi = multi_default() if multi_default is not None else None
        if target == multi:
            return self.inpaint_of(default() if default else target, variant) if masked else target
        sent = target
        if not exists(target):
            target = variant("edit_of", target) or target
        if masked:
            return self.inpaint_of(target, variant, sent)
        if count > 1 and default is not None and target == default() and multi:
            return multi
        return target

    @staticmethod
    def inpaint_of(name: str, variant: Variant, sent: str | None = None) -> str:
        """The mask workflow declared for the name the request sent, else for ``name``, else ``name`` itself."""
        return variant("inpaint_of", sent or name) or variant("inpaint_of", name) or name

    def no_such_model(self, target: str) -> Response | None:
        return _wire.error_response(404, f"Model '{target}' is not available for image editing.", code="model_not_found",
                                    param="model")

    def postcheck(self, entry: WorkflowEntry, fields: Mapping[str, Any], uploads: Sequence[tuple[str, Any]]) -> Response | None:
        refused = super().postcheck(entry, fields, uploads)
        if refused is not None:
            return refused
        name = entry.id.removeprefix(f"{entry.contract.get('intent')}.")
        if _wire.entry_required(entry, "prompt") is True and not fields.get("prompt"):
            _wire.note("prompt", rejected="missing")
            return _wire.error_response(400, "prompt is required")
        if fields.get("prompt"):
            _wire.note("prompt")
        elif not _wire.declared(entry, "prompt"):
            _wire.note("prompt", ignored="workflow does not use prompt")
        pictures = len([part for part, _ in uploads if part in IMAGE_PARTS])
        slots = [asset for asset in _wire.asset_input_names(entry) if asset != MASK_PART]
        needed = len([asset for asset in slots if _wire.entry_required(entry, asset) is True])
        if pictures < needed:
            _wire.note(IMAGE_PARTS[0], rejected="missing_required_image")
            return _wire.error_response(400, f"workflow {name} requires at least {needed} input image(s); {pictures} were provided",
                                        param="image[]", code="missing_required_image")
        if pictures > len(slots):
            _wire.note(IMAGE_PARTS[0], rejected="too_many_images")
            return _wire.error_response(400, f"workflow {name} accepts at most {len(slots)} input image(s); {pictures} were provided",
                                        param="image[]", code="too_many_images")
        masked = any(part == MASK_PART for part, _ in uploads)
        if _wire.entry_required(entry, MASK_PART) is True and not masked:
            _wire.note(MASK_PART, rejected="missing")
            return _wire.error_response(400, f"mask is required for workflow input {MASK_PART}", param=MASK_PART,
                                        code="missing_required_parameter")
        if masked:
            _wire.note(MASK_PART)
        return None


class OpenAIImagesVariations(OpenAIImagesMultipart):
    """``/v1/images/variations``: one picture and no prompt, the narrowest of the image wires."""

    shape_id = "openai.images.variations"
    files = "one"
    size_from_picture = False
    standard_fields = image_extensions.STANDARD_IMAGE_VARIATIONS_FIELDS

    def check_count(self, count: int) -> Response | None:
        if count > 1:
            return _wire.error_response(400, f"/v1/images/variations accepts exactly one input image; {count} were provided",
                                        param=IMAGE_PARTS[1], code="too_many_images")
        return None

    def refine_target(self, target: str | None, *, named: bool, uploads: Sequence[tuple[str, Any]],
                      exists: Callable[[str], bool], variant: Variant = lambda field, name: None) -> str | None:
        return (variant("edit_of", target) or target) if target else target

    def postcheck(self, entry: WorkflowEntry, fields: Mapping[str, Any], uploads: Sequence[tuple[str, Any]]) -> Response | None:
        # The wire has no workflow of its own: the receipt names the edit workflow it ran through.
        _wire.fact("variations_delegated_workflow", entry.id.removeprefix(f"{entry.contract.get('intent')}."))
        return OpenAIImagesJson.postcheck(self, entry, fields, uploads)


class ImageJobs(OpenAIImagesJson):
    """The image jobs route: the request of the JSON images shape, answered as a job object (202, or 200 when the job
    is already over) with a ``Location`` header. Poll and content URLs are the media-jobs routes. A field the wire does not
    know is taken at submit and refused by the run, which fails the job (as the old job route did)."""

    refuses_unknown_at_run = True

    shape_id = "openai.images.jobs"
    not_object_text = "JSON body must be an object"

    def render_job(self, view: RunJobView) -> Response:
        document = JOB_DOCUMENT["job"](view.job_id) if "job" in JOB_DOCUMENT else None
        if document is None:
            return super().render_job(view)
        return JSONResponse(document, status_code=200 if view.status in TERMINAL else 202,
                            headers={"Location": f"/gateway/v1/media/jobs/{view.job_id}"})

    def render_content(self, view: RunJobView, jobs: JobService, caller: CallerContext, request: Any) -> Response | None:
        """The finished job's pictures as the jobs route lists them: each with its id, type and signed links."""
        items = []
        for ref in self.media_refs(view):
            item: dict[str, Any] = {"asset_id": ref.asset_id, "media_type": ref.media_type}
            for key, name in (("asset", "asset_url"), ("link", "url")):
                if request is not None and key in ASSET_URLS:
                    item[name] = ASSET_URLS[key](ref, request)
            items.append(item)
        return JSONResponse({"created": view.updated_at_s, "job_id": view.job_id, "data": items})


class AudioGenerate(Shape):
    """``POST`` a JSON body with a prompt; a sync row answers with the audio bytes, a job row with a job object."""

    shape_id = "openai.audio.json"
    files = "none"
    output_prefix = "audio/"
    timeout_code = "audio_generation_timeout"

    async def render_success(self, view: RunJobView, jobs: JobService, caller: CallerContext,
                             answer: Mapping[str, Any] | None = None) -> Response:
        refs = self.media_refs(view)
        if len(refs) != 1:
            return _wire.error_response(500, "The result is not one audio file", kind="api_error", code="result_shape")
        return Response(content=await asyncio.to_thread(self.read, view, refs[0], jobs, caller), media_type=refs[0].media_type)


class VideoHooks:
    """What a deployment adds to a video create: the model name it serves, the delivery rules it applies to the body and the
    prompt it remembers. The defaults do nothing; the main module installs a subclass in ``VIDEO_HOOKS`` at start."""

    def run_options(self, chosen, frame_rate=None, prepared=None):
        return {}

    def reference_input(self, chosen):
        from gateway.frontend_shapes.video_create import _reference_input
        return _reference_input(chosen)

    def refuse_person_pick(self, body, chosen) -> Response | None:
        """Refuse a request that picks a person in a workflow (``chosen``, the one that runs) that cannot pick one."""
        return None

    async def prepare_inputs(self, request, body, chosen):
        return {"body": body, "probe": None, "assets": {}, "config": {}}

    async def resolve_inputs(self, request, prepared, chosen, spool):
        return {}

    def facts(self, chosen):
        from gateway import video_grid
        return video_grid.video_facts(chosen)

    async def chain_request(self, request, body, row, chosen, public_model, snapshot):
        """Prepare a declared chain run using the deployment's pinned planning data."""
        return _wire.error_response(503, "Chain planning is not configured")

    def resolve_model(self, name: str) -> str | Response:
        """The workflow name a public model name stands for (or the refusal the deployment gives for it)."""
        return name

    def begin_delivery(self, caller: Any, body: Mapping[str, Any]) -> Response | None:
        """Read the delivery controls of the body (metadata mode, prompt keeping); a Response refuses the request."""
        return None

    def prompt_retention(self, caller: Any, body: Mapping[str, Any]) -> str:
        """The keep or forget decision on the prompt, part of the run's identity ("" when the deployment keeps none)."""
        return ""

    def keep_prompt(self, caller: Any, key: str, prompt: str) -> bool:
        """Remember the prompt of a new job under ``key``; True when it was kept."""
        return False

    def check_reference(self, caller: Any, data: bytes, contract: Mapping[str, Any], input_name: str) -> Response | None:
        """Refuse a reference picture before any effect: the deployment's disclosure rule for where it would go, and the
        types the contract's input accepts. No file is stored and nothing is leased; a Response refuses the request."""
        return None

    async def source(self, job_id: str, wire_id: str, caller: Any) -> Any:
        """The stored clip a wire id names, read from its file (a ``VideoSource``), or the refusal to give (a ``SourceRefused``).
        None: this deployment cannot read a source, and the request is refused as an unreadable one."""
        return None


VIDEO_HOOKS: VideoHooks | None = None
EXPIRY_S = 86400                    # how long the answer to a create says a video stays: the old route's day


class OpenAIVideoCreate(VideoViews, Shape):
    """``POST /v1/videos``: a JSON body with a prompt; the answer is a video object that is queued at once."""

    shape_id = "openai.video.create"
    files = "none"
    output_prefix = "video/"
    transport_fields = frozenset({"model", "user"})

    @property
    def wire_name(self) -> str:
        """The OpenAI wire's name for what this shape moves (the object type, and the field that names a source): the
        second part of the shape id. Read from the id so the word is data of the shape, not a literal in the code."""
        return self.shape_id.split(".")[1]

    def default_target(self) -> str | None:
        resolver = DEFAULT_WORKFLOWS.get(self.shape_id)
        return resolver() if resolver is not None else None

    async def to_run_request(self, request, row, snapshot, *, spool):  # type: ignore[override]
        from gateway.frontend_shapes import video_create
        return await video_create.to_run_request(self, request, row, snapshot, spool=spool)

    async def to_response(self, outcome, row, *, jobs, caller, request=None):  # type: ignore[override]
        if isinstance(outcome, RunRefused):
            # The gateway already built the client body of an admission refusal (``refusal_body``): this wire serves
            # the gateway's own vocabulary, so the refusal names its admission reasons there, as every other route
            # does, instead of the bare message the row's error vocabulary would leave.
            if outcome.refusal_body is not None:
                return _wire.refused_body_response(outcome)
            return await super().to_response(outcome, row, jobs=jobs, caller=caller, request=request)
        facts = dict(getattr(getattr(request, "state", None), "video_facts", None) or {})
        recorded = getattr(jobs, "request_facts", lambda *_: None)(outcome.job_id, caller)
        facts = {**facts, **(recorded or {})}
        now = outcome.created_at_s
        prompt = None
        if self.shape_id == OpenAIVideoCreate.shape_id and not getattr(caller, "person_id", None):
            prompt = getattr(getattr(request, "state", None), "video_prompt", None)
        body = {
            "id": self.wire_id(outcome.job_id), "object": self.wire_name, "model": facts.get("model"),
            "azizam_resolved_model": facts.get("resolved_model"), "status": "queued", "progress": 0, "created_at": now,
            "completed_at": None, "expires_at": now + EXPIRY_S, "prompt": prompt,
            "remixed_from_video_id": facts.get("remixed_from_video_id"), "error": None,
            "size": facts.get("size"), "seconds": facts.get("seconds"), "actual_seconds": facts.get("actual_seconds")}
        if facts.get("segments") is not None:
            body.update(total_seconds=facts["total_seconds"], segments=facts["segments"],
                        extended_from_video_id=facts.get("extended_from_video_id"))
        requested = facts.get("requested_seconds", facts.get("seconds"))
        if facts.get("segments") is not None and not facts.get("duration_adjustment_reason"):
            requested = None
        adjusted = None
        try:
            actual = float(facts["length_frames"]) / float(facts["frame_rate"])
            if requested is not None and actual != float(requested):
                from gateway import video_grid
                reason = facts.get("duration_adjustment_reason") or video_grid.stride_reason(None)
                adjusted = f"requested={float(requested):g} actual={float(actual):.4f} reason={reason}"
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            adjusted = None
        headers = _wire.result_headers(row.result_headers, {"duration_adjusted": adjusted})
        return JSONResponse(body, headers=headers)

    async def after_submit(self, request, view: RunJobView, caller) -> None:
        """A new job's prompt goes to the deployment's prompt memory; a replay of an old job keeps nothing again."""
        prompt = getattr(getattr(request, "state", None), "video_prompt", None)
        hooks = VIDEO_HOOKS
        if hooks is not None and prompt and view.disposition == "new":
            hooks.keep_prompt(caller, self.wire_id(view.job_id), prompt)


class OpenAIVideoEdit(OpenAIVideoCreate):
    """``POST /v1/videos/edits``: a prompt and the video to change, named as ``{"video": {"id": ...}}``. The video fills
    the workflow's required asset input as a reference to a stored asset; the core resolves what the reference holds."""

    shape_id = "openai.video.json_source"
    files = "one"

    def file_inputs(self, entry: WorkflowEntry, part_names: list[str]) -> Mapping[str, str]:
        return {}

    async def to_response(self, outcome, row, *, jobs, caller, request=None):  # type: ignore[override]
        return await Shape.to_response(self, outcome, row, jobs=jobs, caller=caller, request=request)

    async def after_submit(self, request, view, caller) -> None:
        return None

    async def to_run_request(self, request, row, snapshot, *, spool):  # type: ignore[override]
        run = await Shape.to_run_request(self, request, row, snapshot, spool=spool)
        if isinstance(run, Response):
            return run
        video = run.inputs.get(self.wire_name)
        source = video.get("id") if isinstance(video, Mapping) else None
        if not isinstance(source, str) or not source:
            return _wire.error_response(400, f"The source is missing: send {{\"{self.wire_name}\": {{\"id\": ...}}}}", param=self.wire_name)
        entry = snapshot.get(run.workflow_id)
        targets = _wire.asset_input_names(entry) if entry is not None else []
        contract = entry.contract if entry is not None else {}
        from gateway.extension_catalog import source_input
        target = source_input(contract)
        if target is None:
            target = next((name for name in targets
                           if any(kind.startswith(self.output_prefix)
                                  for kind in contract["inputs"][name].get("accepts", []))), None)
        if target not in targets:
            return _wire.error_response(400, "This workflow edits no video", param=self.wire_name)
        job_id = self.job_id_of(source)
        if job_id is None:
            return _wire.error_response(400, f"invalid {self.wire_name}_id", param=self.wire_name)
        found = await (VIDEO_HOOKS or VideoHooks()).source(job_id, source, getattr(request.state, "caller", None))
        if found is None:
            return _wire.error_response(404, f"{self.wire_name}_id not found", param=self.wire_name)
        if hasattr(found, "http_status"):
            return _wire.error_response(found.http_status, found.message, param=self.wire_name, code=found.code)
        inputs = {name: value for name, value in run.inputs.items() if name != self.wire_name}
        # The clip is what its file shows: the run keeps the source's own frame rate, and cannot ask for more seconds than it holds.
        if found.fps and _wire.declared(entry, "frame_rate"):
            inputs["frame_rate"] = int(found.fps) if float(found.fps).is_integer() else found.fps
        wanted = inputs.get("seconds")
        if isinstance(wanted, (int, float)) and found.seconds is not None and wanted > found.seconds + 0.05:
            return _wire.error_response(400, f"seconds ({wanted:g}) is longer than the source video ({found.seconds:.2f} s)",
                                        param="seconds")
        ref = MediaRef(digest="", media_type="application/octet-stream", size=0, asset_id=found.asset_id)
        from dataclasses import replace
        return replace(run, inputs=inputs, media={**run.media, target: (ref,)},
                       facts={**run.facts, "remixed_from_video_id": found.wire_id,
                              "source_asset_id": found.asset_id})


class OpenAIVideoRemix(OpenAIVideoCreate):
    """``POST /v1/videos/{video_id}/remix``: a prompt and the id of the video to change. The id is read from the path; the
    run is the edit shape's, with that id as the source."""

    shape_id = "openai.video.remix"
    files = OpenAIVideoEdit.files
    file_inputs = OpenAIVideoEdit.file_inputs

    async def to_run_request(self, request, row, snapshot, *, spool):  # type: ignore[override]
        from gateway.frontend_shapes import video_create
        body = await video_create.read_body(self, request)
        if isinstance(body, Response):
            return body
        # Read the same edit wire with its source supplied by the route, never by a second body id.
        payload = json.dumps({**body, self.wire_name: {"id": request.path_params.get("video_id")}}).encode()

        async def receive():
            return {"type": "http.request", "body": payload, "more_body": False}

        headers = [(key, value) for key, value in request.scope["headers"]
                   if key.lower() not in (b"content-type", b"content-length")]
        headers += [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
        adapted = Request({**request.scope, "headers": headers}, receive)
        run = await OpenAIVideoEdit.to_run_request(self, adapted, row, snapshot, spool=spool)
        if not isinstance(run, Response):
            request.state.video_facts = dict(run.facts)
            request.state.video_prompt = run.inputs.get("prompt")
        return run
