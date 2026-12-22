"""Identity-preserving scenes: put real people from reference photos into a new scene.

Why this module exists. A reference-edit model keeps a person's face only when it
sees the whole photo plus a roomy, sharp head reference per person, each tagged
``<imageN>`` in the prompt. Tiny face crops and free-text references make the
model invent a similar-looking stranger. This module builds that input, runs the
composition several times, scores every result with :mod:`gateway.likeness`
against the real faces, and returns the best one with the scores.

Measured on the baby-and-grandmother photo (docs/IDENTITY_LIKENESS.md): the
tagged multi-reference edit alone reaches 0.6 similarity for the adult and about
0.5 for the infant. A head-swap LoRA pass after it lowered both scores, so this
pipeline has no swap pass.

Version 2 adds several reference photos per person, per-person head refinement,
prompt steering away from profile poses and progress callbacks for async jobs.

The module is pure apart from Pillow image handling. The face sidecar and the
ComfyUI call arrive through :class:`IdentityDeps`, so it is tested with fakes.
"""

from __future__ import annotations

import asyncio
import copy
import io
import itertools
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Sequence

from PIL import Image, ImageOps

from gateway import config_layers
from gateway import likeness
from gateway import openai_media_schemas
from gateway.likeness import FaceRecord, Person

def load_profile(path=None, *, overrides=None) -> Mapping[str, Any]:
    """Resolve and validate one identity profile before scene work begins."""
    import json
    from pathlib import Path
    import yaml
    from jsonschema import validate
    from gateway.config_runtime import bound_snapshot
    root = Path(__file__).resolve().parents[1] / "registry" / "defaults"
    release = yaml.safe_load((root / "identity.yml").read_text())["profile"]
    snapshot = bound_snapshot() if path is None else None
    section = (snapshot.config.get("identity") or {}) if snapshot else {}
    if path is not None:
        section = yaml.safe_load(Path(path).read_text())
    owner = section.get("profile") or {}
    result = {**release, **owner, **(overrides or {})}
    # A language is added beside the others; it does not replace them.
    result["lexicon"] = {**release["lexicon"], **(owner.get("lexicon") or {}), **((overrides or {}).get("lexicon") or {})}
    schema = json.loads((root / "identity.schema.json").read_text())["properties"]["profile"]
    validate(result, schema)
    for _, message in _rule_breaks(result):
        raise ValueError(message)
    return result


def _rule_breaks(profile: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(pointer, message) for each rule across entries that the schema cannot state."""
    breaks: list[tuple[str, str]] = []
    if profile["default_refs_per_person"] > profile["max_refs_per_person"]:
        breaks.append(("/profile/default_refs_per_person", "default reference count exceeds profile capacity"))
    edit = profile["edit"]
    if edit["attempts"] > edit["max_attempts"] or edit["steps"] > edit["max_steps"]:
        breaks.append(("/profile/edit", "a default attempt or step count exceeds its maximum"))
    for language in profile["lexicon"].values():
        for rule in language["profile_rules"]:
            try:
                re.compile(rule["pattern"])
            except re.error:
                breaks.append(("/profile/lexicon", "a profile rule is not a valid regular expression"))
    return breaks


def profile_problems(section: Mapping[str, Any], context: Mapping[str, Any]) -> list[config_layers.Problem]:
    """The identity section's rule for the config API: a profile that cannot run is refused when it is saved."""
    try:
        breaks = _rule_breaks(section["profile"])
    except (KeyError, TypeError, AttributeError):
        return []  # the schema reports the shape
    return [config_layers.Problem(pointer, "invalid_profile", config_layers.INVALID, message)
            for pointer, message in breaks]


DEFAULT_PROFILE = load_profile()
# Compatibility exports; operational reads use the request's resolved profile.
MAX_IMAGE_SLOTS = DEFAULT_PROFILE["max_image_slots"]
MAX_REFS_PER_PERSON = DEFAULT_PROFILE["max_refs_per_person"]
DEFAULT_REFS_PER_PERSON = DEFAULT_PROFILE["default_refs_per_person"]
HEAD_LONG_SIDE = DEFAULT_PROFILE["head_long_side"]
HEAD_BOX_SCALE = DEFAULT_PROFILE["head_box_scale"]
HEAD_RISE = DEFAULT_PROFILE["head_rise"]
MIN_REF_FACE_PX = DEFAULT_PROFILE["min_ref_face_px"]



class IdentityError(ValueError):
    """The request cannot be run (no face found, bad box, too many people)."""

    def __init__(
        self,
        message: str,
        *,
        param: str | None = None,
        domain: str | None = None,
        logical_param: str | None = None,
        code: str = "invalid_request",
        faces: list[dict[str, Any]] | None = None,
    ) -> None:
        if param is not None and logical_param is not None:
            raise TypeError("param and logical_param are mutually exclusive")
        if logical_param is not None and domain is None:
            raise TypeError("domain is required with logical_param")
        super().__init__(message)
        self.domain = domain
        self.logical_param = logical_param
        self.param = openai_media_schemas.wire_error_param(domain, logical_param) if logical_param is not None else param
        self.code = code
        self.faces = faces  # detected faces to choose from, for ambiguous_faces errors


@dataclass
class RefSource:
    """One reference photo of a person: the photo index and, optionally, where the face is."""

    image: int = 0
    box: tuple[float, float, float, float] | None = None
    generate: bool = True   # False: use this photo for scoring only (sunglasses, profile, tiny face)


@dataclass
class PersonSpec:
    label: str | None = None
    image: int = 0                                   # index into the reference photos
    box: tuple[float, float, float, float] | None = None  # x1,y1,x2,y2 in that photo's pixels
    description: str | None = None
    infant: bool | None = None
    more: list[RefSource] = field(default_factory=list)  # further photos of the same person
    generate_first: bool = True
    auto: bool = False   # created by auto-detection, not by the caller

    def sources(self) -> list[RefSource]:
        return [RefSource(self.image, self.box, self.generate_first), *self.more]


ProgressFn = Callable[[str, float, dict[str, Any]], None]


@dataclass
class SceneRequest:
    photos: list[bytes]
    prompt: str
    people: list[PersonSpec] = field(default_factory=list)
    attempts: int | None = None                      # None here and below: the profile's edit block
    seed: int = 0
    resolution: int | None = None                    # None: chosen from the number of reference images
    steps: int | None = None
    cfg: float | None = None
    only_listed_people: bool = True
    photo_as_canvas: bool = True
    stop_when_pass: bool = True
    facing_each_other: bool = False   # require both heads turned toward each other (two people)
    pooling: str = "best"             # how several reference photos of one person are scored
    max_refs_per_person: int | None = None  # reference heads sent to the generator per person
    refine: str = "auto"              # off | auto (people below the match threshold) | all
    refine_attempts: int | None = None  # seeds tried per person in the refinement pass
    pose_policy: str = "likeness"     # likeness: steer away from profile; as_written: leave the prompt alone
    thresholds: Mapping[str, float] | None = None
    on_progress: ProgressFn | None = None
    profile: Mapping[str, Any] = field(default_factory=load_profile)

    def __post_init__(self):
        self.profile = load_profile(overrides=self.profile)
        if self.max_refs_per_person is None:
            self.max_refs_per_person = self.profile["default_refs_per_person"]
        for name in ("attempts", "steps", "cfg", "refine_attempts"):
            if getattr(self, name) is None:
                setattr(self, name, self.profile["edit"][name])


@dataclass
class IdentityDeps:
    analyze: Callable[[bytes, str], Awaitable[list[dict[str, Any]]]]   # (image, model) -> faces
    run_workflow: Callable[[dict[str, Any], dict[str, bytes]], Awaitable[bytes]]  # (graph, {LoadImage node: png}) -> png
    models: Sequence[str] | None = None   # None: the request's recogniser block names them


@dataclass
class ResolvedPerson:
    label: str
    spec: PersonSpec
    person: Person
    heads: list[bytes]                 # roomy reference heads, best first
    face_bbox: tuple[float, float, float, float]
    age: int | None
    gender: str | None
    sources_used: list[tuple[FaceRecord, int]] = field(default_factory=list)   # (face, photo) behind the heads
    primary_photo: int = 0                                                      # photo of the best reference face
    reason: str = "box"                                                         # how the anchor face was chosen

    @property
    def head_png(self) -> bytes:
        return self.heads[0] if self.heads else b""


@dataclass
class SceneResult:
    image: bytes
    report: dict[str, Any]
    attempts: list[dict[str, Any]]
    people: list[dict[str, Any]]
    seconds: float
    refinements: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)
    prompt_used: str = ""


# ----------------------------------------------------------------- pure helpers


def head_crop_box(
    face_bbox: Sequence[float], image_size: tuple[int, int], *, profile: Mapping[str, Any] | None = None
) -> tuple[int, int, int, int]:
    """A roomy square box around the head (hair and some shoulder), inside the image."""
    profile = profile or DEFAULT_PROFILE
    x1, y1, x2, y2 = face_bbox
    width, height = image_size
    side = max(x2 - x1, y2 - y1) * profile["head_box_scale"]
    side = min(side, float(min(width, height)))
    cx = (x1 + x2) / 2
    cy = (y1 + y2) / 2 - (y2 - y1) * profile["head_rise"]
    left = min(max(cx - side / 2, 0.0), width - side)
    top = min(max(cy - side / 2, 0.0), height - side)
    return int(round(left)), int(round(top)), int(round(left + side)), int(round(top + side))


def head_reference_png(photo: bytes, face_bbox: Sequence[float], *, profile: Mapping[str, Any] | None = None) -> bytes:
    """Crop a roomy head from the ORIGINAL photo and scale it up to a usable size."""
    profile = profile or DEFAULT_PROFILE
    with Image.open(io.BytesIO(photo)) as opened:
        image = ImageOps.exif_transpose(opened).convert("RGB")
    crop = image.crop(head_crop_box(face_bbox, image.size, profile=profile))
    longest = max(crop.size)
    if longest < profile["head_long_side"]:
        factor = profile["head_long_side"] / longest
        crop = crop.resize((round(crop.width * factor), round(crop.height * factor)), Image.LANCZOS)
    out = io.BytesIO()
    crop.save(out, format="PNG")
    return out.getvalue()


def describe(age: int | None, gender: str | None, *, profile: Mapping[str, Any] | None = None) -> str:
    """A short visual description used to tell the people apart in the prompt."""
    if age is not None and age <= (profile or DEFAULT_PROFILE)["recogniser"]["infant_max_age"]:
        return "a baby"
    noun = {"female": "woman", "male": "man"}.get(gender or "", "person")
    if age is not None and age <= 12:
        return "a " + {"female": "girl", "male": "boy"}.get(gender or "", "child")
    if age is not None and age >= 60:
        return f"an older {noun}"
    return f"a {noun}"


def reference_quality(face: FaceRecord) -> float:
    """How useful a face is as a generation reference: big, confidently detected, facing the camera."""
    size = min(face.width, 400.0) / 400.0
    yaw = face.yaw
    frontal = 1.0 if yaw is None else max(0.0, 1.0 - abs(yaw) / 0.6)
    return size * face.det_score * (0.4 + 0.6 * frontal)


def best_match_face(
    faces: Sequence[FaceRecord], anchors: Sequence[FaceRecord], minimum: float, *, profile: Mapping[str, Any] | None = None
) -> tuple[FaceRecord | None, float]:
    """The face in a photo that looks most like any anchor face, and its similarity."""
    profile = profile or DEFAULT_PROFILE
    best: FaceRecord | None = None
    best_sim = -1.0
    for face in faces:
        if face.width < profile["min_ref_face_px"]:
            continue
        for anchor in anchors:
            shared = [m for m in face.embeddings if m in anchor.embeddings]
            if not shared:
                continue
            sim = sum(likeness.cosine(face.embeddings[m], anchor.embeddings[m]) for m in shared) / len(shared)
            if sim > best_sim:
                best, best_sim = face, sim
    return (best, best_sim) if best is not None and best_sim >= minimum else (None, best_sim)


def _words(profile: Mapping[str, Any], key: str) -> str:
    """One pattern for a word list of every language; it matches nothing when every list is empty."""
    words = [re.escape(word) for language in profile["lexicon"].values() for word in language[key]]
    return "|".join(words) or r"(?!)"


STEERING_SENTENCE = DEFAULT_PROFILE["edit"]["steering_sentence"]


def steer_prompt(
    prompt: str, policy: str, *, profile: Mapping[str, Any] | None = None
) -> tuple[str, list[dict[str, str]]]:
    """Move a pose request toward what keeps likeness. Returns (prompt, warnings).

    Under ``likeness`` a profile or forehead-touching phrase is rewritten and a warning says so;
    under ``as_written`` the prompt is untouched and the warning only states the risk.
    """
    profile = profile or DEFAULT_PROFILE
    negated = re.compile(rf"\b(?:{_words(profile, 'negations')})\W+(?:\w+\W+){{0,2}}$", re.I)
    rules = [rule for language in profile["lexicon"].values() for rule in language["profile_rules"]]
    warnings: list[dict[str, str]] = []
    out = prompt
    hit = False
    for rule in rules:
        replacement = rule["replacement"]
        def rewrite(match: re.Match[str]) -> str:
            nonlocal hit
            if negated.search(match.string[max(0, match.start() - 24): match.start()]):
                return match.group(0)  # "not in profile" asks for the opposite: leave it alone
            hit = True
            return replacement if policy == "likeness" else match.group(0)

        out = re.sub(rule["pattern"], rewrite, out, flags=re.I)
    if hit:
        if policy == "likeness":
            warnings.append({
                "code": "pose_rewritten",
                "param": "prompt",
                "message": (
                    "The prompt asked for a profile or touching foreheads. Profile views and overlapping faces destroy "
                    "likeness, so the pose was changed to a three-quarter view with the heads close together. "
                    "Send pose_policy=as_written to keep your wording, at the cost of likeness."
                ),
            })
        else:
            warnings.append({
                "code": "pose_risks_likeness",
                "param": "prompt",
                "message": "The prompt asks for a profile or touching foreheads; expect low likeness scores.",
            })
    if policy == "likeness":
        out = f"{out.strip()} {profile['edit']['steering_sentence']}"
    return out, warnings


def auto_resolution(image_count: int, *, profile: Mapping[str, Any] | None = None) -> int:
    """Per-reference pixel budget: fewer pixels per image as the number of references grows."""
    edit = (profile or DEFAULT_PROFILE)["edit"]
    return next(
        (step["pixels"] for step in edit["resolution_steps"] if image_count <= step["max_images"]), edit["resolution"]
    )


def build_prompt(
    user_prompt: str,
    people: Sequence[ResolvedPerson],
    *,
    photo_as_canvas: bool,
    only_listed_people: bool,
    profile: Mapping[str, Any] | None = None,
) -> str:
    """Tag every input ``<imageN>`` and say what each one is for."""
    parts: list[str] = []
    slot = 1
    if photo_as_canvas:
        parts.append(
            f"<image{slot}> is the original photo. Use it only for clothing, setting and light: "
            "do not copy its composition, its poses or any other person in it."
        )
        slot += 1
    for rp in people:
        desc = rp.spec.description or describe(rp.age, rp.gender, profile=profile)
        tags = [f"<image{slot + k}>" for k in range(len(rp.heads))]
        slot += len(rp.heads)
        if len(tags) == 1:
            parts.append(
                f"{tags[0]} is the identity reference for {rp.label} ({desc}): "
                "copy this exact face, hair colour and style, eye colour and any glasses."
            )
        else:
            joined = ", ".join(tags[:-1]) + f" and {tags[-1]}"
            parts.append(
                f"{joined} are {len(tags)} photos of the same person, {rp.label} ({desc}): "
                "combine them into one consistent face, with this exact hair colour and style, eye colour and any glasses."
            )
    parts.append(user_prompt.strip())
    if only_listed_people:
        names = ", ".join(rp.label for rp in people)
        parts.append(f"Create a new photograph that shows only these people and nobody else: {names}.")
    parts.append(
        "Every face must be the same person as its identity reference, "
        "photorealistic, sharp, natural skin."
    )
    return " ".join(parts)


def prepare_workflow(
    template: Mapping[str, Any],
    *,
    image_nodes: Sequence[str],
    used_images: int,
    prompt_node: str,
    seed_node: str,
    prompt: str,
    seed: int,
    resolution: int,
    steps: int,
    cfg: float,
) -> dict[str, Any]:
    """Copy the template, drop unused image slots, fill prompt, seed and sizes."""
    if used_images > len(image_nodes):
        raise IdentityError(
            f"the workflow has {len(image_nodes)} image slots; {used_images} were needed",
            param="people",
        )
    graph = copy.deepcopy(dict(template))
    for index, node_id in enumerate(image_nodes, start=1):
        if index <= used_images:
            continue
        graph.pop(node_id, None)
        for node in graph.values():
            if isinstance(node, dict):
                node.get("inputs", {}).pop(f"images.image_{index}", None)
    encoder = graph[prompt_node]["inputs"]
    encoder["prompt"] = prompt
    encoder["resolution"] = int(resolution)
    sampler = graph[seed_node]["inputs"]
    sampler["seed"] = int(seed)
    sampler["steps"] = int(steps)
    sampler["cfg"] = float(cfg)
    return graph


def _inside(point: tuple[float, float], box: Sequence[float]) -> bool:
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


def pick_face(
    faces: Sequence[Mapping[str, Any]], box: Sequence[float] | None
) -> Mapping[str, Any] | None:
    """The face a person spec points at: inside ``box``, else the largest face."""
    if not faces:
        return None
    if box is None:
        return max(faces, key=lambda f: f["bbox"][2] - f["bbox"][0])
    inside = [
        f for f in faces
        if _inside(((f["bbox"][0] + f["bbox"][2]) / 2, (f["bbox"][1] + f["bbox"][3]) / 2), box)
    ]
    return max(inside, key=lambda f: f["bbox"][2] - f["bbox"][0]) if inside else None


# ---------------------------------------------------------------- orchestration


def _emit(req: SceneRequest, phase: str, fraction: float, **detail: Any) -> None:
    if req.on_progress is not None:
        try:
            req.on_progress(phase, max(0.0, min(1.0, fraction)), detail)
        except Exception:  # noqa: BLE001  progress must never break the run
            pass


def _models(deps: IdentityDeps, rules: Mapping[str, Any]) -> Sequence[str]:
    return deps.models or rules["models"]


async def _faces(deps: IdentityDeps, image: bytes, rules: Mapping[str, Any]) -> list[FaceRecord]:
    per_model = {model: await deps.analyze(image, model) for model in _models(deps, rules)}
    return likeness.merge_models(per_model, join_iou=rules["join_iou"])


# ---- who is who: one face per person, chosen from the cues the caller gave -------------------

ASSIGN_MIN_MARGIN = 0.3   # best assignment must beat the next best by this much, else the caller must give boxes

_GENDER_MIN_AGE = 12   # the gender estimate is not trusted on small children


def _cue_text(spec: PersonSpec, label: str) -> str:
    return f"{label} {spec.description or ''}"


def pair_score(
    spec: PersonSpec, label: str, face: FaceRecord, youngest: int | None,
    *, profile: Mapping[str, Any] | None = None,
) -> tuple[float, str | None]:
    """How well one face fits one person's cues, and the reason when a cue fired.

    Cues: ``infant`` (the youngest face), age words ("grandma", "toddler", "man"...) against the age
    estimate, and gender words against the gender estimate. No cue gives (0, None).
    """
    score = 0.0
    reason: str | None = None
    age = face.age
    if spec.infant is True and age is not None and youngest is not None:
        score += 1.0 - min(1.0, max(0, age - youngest) / 25.0)
        reason = "infant-youngest"
    elif spec.infant is False and age is not None and age <= (profile or DEFAULT_PROFILE)["recogniser"]["infant_max_age"]:
        score -= 0.5
        reason = "age-match"
    profile = profile or DEFAULT_PROFILE
    text = _cue_text(spec, label)
    for band in (band for language in profile["lexicon"].values() for band in language["age_bands"]):
        if re.search(rf"\b(?:{'|'.join(map(re.escape, band['words']))})\b", text, re.I):
            low, high = band["low"], band["high"]
            if age is not None:
                gap = 0 if low <= age <= high else min(abs(age - low), abs(age - high))
                score += max(0.0, 1.0 - gap / 20.0)
            reason = reason or "age-match"
            break
    if face.gender and (age is None or age >= _GENDER_MIN_AGE):
        female, male = (re.search(rf"\b(?:{_words(profile, key)})\b", text, re.I) for key in ("female", "male"))
        if female and not male:
            score += 0.5 if face.gender == "female" else -0.5
            reason = reason or "age-match"
        elif male and not female:
            score += 0.5 if face.gender == "male" else -0.5
            reason = reason or "age-match"
    return score, reason


def face_listing(faces: Sequence[FaceRecord], photo: int) -> list[dict[str, Any]]:
    return [
        {
            "photo": photo,
            "bbox": [round(v, 1) for v in f.bbox],
            "age_estimate": f.age,
            "gender_estimate": f.gender,
            "det_score": round(f.det_score, 3),
        }
        for f in sorted(faces, key=lambda f: f.bbox[0])
    ]


def _ambiguous(photo: int, faces: Sequence[FaceRecord], why: str) -> IdentityError:
    listing = face_listing(faces, photo)
    return IdentityError(
        f"{why} Pass people[].box = [x1, y1, x2, y2] (a face from the list in `faces`, in photo {photo} pixels) "
        "for each person, or add cues: infant:true, or words like grandma, toddler, man in label or description.",
        param="people",
        code="ambiguous_faces",
        faces=listing,
    )


def assign_faces(
    photo: int,
    wanted: Sequence[tuple[PersonSpec, str]],
    faces: Sequence[FaceRecord],
    *, profile: Mapping[str, Any] | None = None,
) -> list[tuple[FaceRecord, str]]:
    """One face per person, no face twice. Raises ``ambiguous_faces`` instead of guessing.

    Tries every one-to-one assignment (the profile bounds the people), scores it by the cues, and accepts the best
    only if it beats the second best by ``ASSIGN_MIN_MARGIN``. A lone person with a lone face needs no cue.
    """
    profile = profile or DEFAULT_PROFILE
    usable = [f for f in faces if f.width >= profile["min_ref_face_px"]]
    if len(wanted) > len(usable):
        raise _ambiguous(photo, faces, f"{len(wanted)} people were named but photo {photo} has {len(usable)} usable face(s).")
    if len(wanted) == 1 and len(usable) == 1:
        return [(usable[0], "only-face")]
    ages = [f.age for f in usable if f.age is not None]
    youngest = min(ages) if ages else None
    pair = [[pair_score(spec, label, f, youngest, profile=profile) for f in usable] for spec, label in wanted]
    results: list[tuple[float, tuple[int, ...]]] = []
    for chosen in itertools.permutations(range(len(usable)), len(wanted)):
        results.append((sum(pair[i][c][0] for i, c in enumerate(chosen)), chosen))
    results.sort(key=lambda r: r[0], reverse=True)
    best_total, best = results[0]
    runner_up = results[1][0] if len(results) > 1 else None
    if runner_up is not None and best_total - runner_up < ASSIGN_MIN_MARGIN:
        raise _ambiguous(photo, faces, f"Cannot tell which of the {len(usable)} faces in photo {photo} is which person.")
    out: list[tuple[FaceRecord, str]] = []
    for i, c in enumerate(best):
        reason = pair[i][c][1]
        if reason is None:
            # No cue for this person: the cued people took their faces and exactly one face was left over.
            if len(usable) - len(wanted) > 0:
                raise _ambiguous(photo, faces, f"Cannot tell which face in photo {photo} is {wanted[i][1]}.")
            reason = "only-remaining-face"
        out.append((usable[c], reason))
    return out


async def resolve_people(
    req: SceneRequest,
    deps: IdentityDeps,
    *,
    with_heads: bool = True,
    warnings: list[dict[str, str]] | None = None,
) -> list[ResolvedPerson]:
    profile = req.profile
    rules = profile["recogniser"]
    if not req.photos:
        raise IdentityError("at least one reference photo is required", domain="identity_scene", logical_param="reference_photos")
    detected: dict[int, list[FaceRecord]] = {}

    async def faces_of(index: int) -> list[FaceRecord]:
        if index not in detected:
            if not 0 <= index < len(req.photos):
                raise IdentityError(f"people[].image {index} has no matching photo", param="people")
            detected[index] = await _faces(deps, req.photos[index], rules)
        return detected[index]

    specs = list(req.people)
    if not specs and len(req.photos) == 1:  # auto: every usable face in the photo, left to right
        faces = [f for f in await faces_of(0) if f.width >= profile["min_ref_face_px"]]
        if not faces:
            raise IdentityError("no face was found in the reference photo", domain="identity_scene", logical_param="reference_photos", code="no_face")
        specs = [PersonSpec(label=f"person {i + 1}", image=0, box=tuple(f.bbox), auto=True) for i, f in enumerate(faces)]
    elif not specs:  # auto with several photos: the largest face of each photo is one person
        specs = []
        for i in range(len(req.photos)):
            faces = [f for f in await faces_of(i) if f.width >= profile["min_ref_face_px"]]
            if not faces:
                raise IdentityError(f"no face was found in photo {i}", domain="identity_scene", logical_param="reference_photos", code="no_face")
            largest = max(faces, key=lambda f: f.width)
            specs.append(PersonSpec(label=f"person {i + 1}", image=i, box=tuple(largest.bbox), auto=True))
    max_people = profile["edit"]["max_people"]
    if len(specs) > max_people:
        raise IdentityError(f"at most {max_people} people are supported", param="people")
    labels = [spec.label or f"person {n}" for n, spec in enumerate(specs, start=1)]
    if len(set(labels)) != len(labels):
        raise IdentityError("people labels must be unique", param="people")

    # Phase 1: the anchor face of every person, one face per person.
    anchors: list[tuple[FaceRecord, str]] = [None] * len(specs)  # type: ignore[list-item]
    unboxed: dict[int, list[int]] = {}
    for n, spec in enumerate(specs):
        source = spec.sources()[0]
        faces = await faces_of(source.image)
        if source.box is None:
            unboxed.setdefault(source.image, []).append(n)
            continue
        chosen = (pick_face([{"bbox": f.bbox, "face": f} for f in faces], source.box) or {}).get("face")
        if chosen is None:
            raise IdentityError(
                f"no face was found for {labels[n]} in photo {source.image} inside the given box",
                param="people", code="no_face", faces=face_listing(faces, source.image),
            )
        anchors[n] = (chosen, "auto" if spec.auto else "box")
    for photo, members in unboxed.items():
        faces = await faces_of(photo)
        taken = [a[0].bbox for k, a in enumerate(anchors) if a is not None and specs[k].sources()[0].image == photo]
        free = [f for f in faces if all(tuple(f.bbox) != tuple(b) for b in taken)]
        if not faces:
            raise IdentityError(f"no face was found in photo {photo}", param="people", code="no_face")
        picked = assign_faces(photo, [(specs[n], labels[n]) for n in members], free, profile=profile)
        for n, choice in zip(members, picked):
            anchors[n] = choice
    seen: dict[tuple[int, tuple[float, ...]], str] = {}
    for n, spec in enumerate(specs):
        key = (spec.sources()[0].image, tuple(round(v, 1) for v in anchors[n][0].bbox))
        if key in seen:
            raise IdentityError(
                f"{labels[n]} and {seen[key]} point at the same face in photo {key[0]}; give each person a different box",
                param="people", code="same_face", faces=face_listing(await faces_of(key[0]), key[0]),
            )
        seen[key] = labels[n]

    # Phase 2: further photos of each person (sources after the anchor), one face per person per photo.
    extra_claimed: dict[int, list[tuple[float, ...]]] = {}
    resolved: list[ResolvedPerson] = []
    for n, spec in enumerate(specs):
        label = labels[n]
        anchor_face, reason = anchors[n]
        anchor_source = spec.sources()[0]
        found: list[tuple[FaceRecord, int]] = [(anchor_face, anchor_source.image)]
        scoring_only: set[int] = set() if anchor_source.generate else {0}
        if anchor_face.width < profile["min_ref_face_px"]:
            raise IdentityError(
                f"the face of {label} in photo {anchor_source.image} is only {anchor_face.width:.0f}px wide; "
                "use a photo with a larger face",
                param="people", code="face_too_small",
            )
        for source in spec.sources()[1:]:
            faces = await faces_of(source.image)
            if source.box is not None:
                chosen_face = (pick_face([{"bbox": f.bbox, "face": f} for f in faces], source.box) or {}).get("face")
                if chosen_face is None:
                    raise IdentityError(
                        f"no face was found for {label} in photo {source.image} inside the given box",
                        param="people", code="no_face", faces=face_listing(faces, source.image),
                    )
            else:
                # An extra photo may hold several people: take the unclaimed face that looks like this person.
                claimed = extra_claimed.setdefault(source.image, [])
                free = [f for f in faces if tuple(f.bbox) not in claimed]
                infant = likeness.Person(label, tuple(f for f, _ in found), spec.infant).is_infant(rules["infant_max_age"])
                minimum = rules["ref_match_min_infant" if infant else "ref_match_min"]
                chosen_face, similarity = best_match_face(free, [f for f, _ in found], minimum, profile=profile)
                if chosen_face is None:
                    if warnings is not None:
                        warnings.append({
                            "code": "reference_skipped",
                            "param": label,
                            "message": (
                                f"photo {source.image} was not used for {label}: no face in it looks like them "
                                f"(best match {max(similarity, 0):.2f}). Give a box to force it."
                            ),
                        })
                    continue
                claimed.append(tuple(chosen_face.bbox))
            if chosen_face.width < profile["min_ref_face_px"]:
                continue
            found.append((chosen_face, source.image))
            if not source.generate:
                scoring_only.add(len(found) - 1)
        # Best reference first: a larger, sharper face gives the generator more to copy.
        eligible = [fp for k, fp in enumerate(found) if k not in scoring_only] or list(found)
        ranked = sorted(eligible, key=lambda fp: reference_quality(fp[0]), reverse=True)
        keep = ranked[: max(1, min(req.max_refs_per_person, profile["max_refs_per_person"]))]
        primary = anchor_face   # the chosen face, reported as such; ranking only orders what is sent
        resolved.append(
            ResolvedPerson(
                label=label,
                spec=spec,
                person=Person(label=label, faces=tuple(f for f, _ in found), infant=spec.infant),
                heads=(await asyncio.to_thread(lambda: [head_reference_png(req.photos[i], f.bbox, profile=profile) for f, i in keep]))
                if with_heads else [],
                face_bbox=primary.bbox,
                age=primary.age,
                gender=primary.gender,
                sources_used=keep,
                primary_photo=anchor_source.image,
                reason=reason,
            )
        )
    return resolved


# -------------------------------------------------------------------- refinement

def _fill(template: str, **values: str) -> str:
    """Put the named values into an owner's template in one pass; any other brace is text."""
    return re.sub(r"\{(%s)\}" % "|".join(values), lambda match: values[match[1]], template)


def where_in_frame(face_bbox: Sequence[float], image_width: int) -> str:
    """Where a face sits horizontally, in words the edit model can follow."""
    centre = (face_bbox[0] + face_bbox[2]) / 2 / max(1, image_width)
    return "left" if centre < 0.4 else "right" if centre > 0.6 else "middle"


def _score_of(report: Mapping[str, Any], label: str) -> float:
    for entry in report["people"]:
        if entry["label"] == label:
            return entry["match"]["score"] if entry.get("match") else -1.0
    return -1.0


def refinement_improves(
    before: Mapping[str, Any], after: Mapping[str, Any], label: str, *, profile: Mapping[str, Any] | None = None
) -> bool:
    """Keep a pass only if the person gained and nobody else lost (and no new face appeared)."""
    rules = (profile or DEFAULT_PROFILE)["recogniser"]
    if _score_of(after, label) < _score_of(before, label) + rules["refine_min_gain"]:
        return False
    for entry in before["people"]:
        if entry["label"] != label and _score_of(after, entry["label"]) < _score_of(before, entry["label"]) - rules["refine_max_other_drop"]:
            return False
    return after["overall"]["extra_faces"] <= before["overall"]["extra_faces"]


async def refine_people(
    req: SceneRequest,
    deps: IdentityDeps,
    people: Sequence[ResolvedPerson],
    image: bytes,
    report: dict[str, Any],
    *,
    template: Mapping[str, Any],
    image_nodes: Sequence[str],
    prompt_node: str,
    seed_node: str,
    resolution: int,
    progress_range: tuple[float, float] = (0.6, 0.95),
) -> tuple[bytes, dict[str, Any], list[dict[str, Any]]]:
    """Refine each person in its own pass: edit the whole picture with only that person's references.

    A crop-and-paste of the head was tried first and rejected: the edit model re-poses and re-sizes the
    head, so the pasted face does not fit the old one and the picture shows two heads. Editing the whole
    picture keeps the layout; the guard below catches any pass that changes the other person.

    People are handled worst score first. A pass is kept only when it helps that person and hurts nobody.
    """
    log: list[dict[str, Any]] = []
    if req.refine == "off" or not people:
        return image, report, log
    by_label = {rp.label: rp for rp in people}
    order = sorted(by_label, key=lambda label: _score_of(report, label))
    todo = [
        label for label in order
        if req.refine == "all" or not next(e for e in report["people"] if e["label"] == label).get("meets_threshold")
    ]
    total_passes = max(1, len(todo) * req.refine_attempts)
    done = 0
    for label in todo:
        rp = by_label[label]
        for attempt in range(req.refine_attempts):
            entry = next(e for e in report["people"] if e["label"] == label)
            if not entry.get("match"):
                break
            if req.refine == "auto" and entry.get("meets_threshold"):
                break
            _emit(req, "refine", progress_range[0] + (progress_range[1] - progress_range[0]) * done / total_passes,
                  person=label, attempt=attempt + 1)
            with Image.open(io.BytesIO(image)) as current:
                width = current.width
            uploads = {image_nodes[0]: image}
            for k, head in enumerate(rp.heads, start=1):
                uploads[image_nodes[k]] = head
            tags = [f"<image{k + 1}>" for k in range(1, len(uploads))]
            refs = tags[0] if len(tags) == 1 else ", ".join(tags[:-1]) + f" and {tags[-1]} (photos of the same person)"
            who = rp.spec.description or describe(rp.age, rp.gender, profile=req.profile)
            graph = prepare_workflow(
                template, image_nodes=image_nodes, used_images=len(uploads),
                prompt_node=prompt_node, seed_node=seed_node,
                prompt=_fill(req.profile["edit"]["refine_prompt"],
                             where=where_in_frame(entry["match"]["bbox"], width), who=who, refs=refs),
                seed=req.seed + 1000 + 17 * attempt + len(log), resolution=resolution,
                steps=req.steps, cfg=req.cfg,
            )
            candidate = await deps.run_workflow(graph, uploads)
            rules = req.profile["recogniser"]
            cand_report = likeness.check_likeness(
                [p.person for p in people], await _faces(deps, candidate, rules),
                models=_models(deps, rules), recogniser=rules,
                thresholds=req.thresholds, allow_extra_faces=not req.only_listed_people, pooling=req.pooling,
            )
            accepted = refinement_improves(report, cand_report, label, profile=req.profile)
            log.append({
                "person": label,
                "pass": attempt + 1,
                "score_before": round(_score_of(report, label), 4),
                "score_after": round(_score_of(cand_report, label), 4),
                "others_before": {e["label"]: round(_score_of(report, e["label"]), 4) for e in report["people"] if e["label"] != label},
                "others_after": {e["label"]: round(_score_of(cand_report, e["label"]), 4) for e in cand_report["people"] if e["label"] != label},
                "accepted": accepted,
            })
            done += 1
            if accepted:
                image, report = candidate, cand_report
    return image, report, log


async def run_identity_scene(
    req: SceneRequest,
    deps: IdentityDeps,
    *,
    template: Mapping[str, Any],
    image_nodes: Sequence[str],
    prompt_node: str,
    seed_node: str,
) -> SceneResult:
    profile = req.profile
    started = time.monotonic()
    if not req.prompt.strip():
        raise IdentityError("prompt is required", param="prompt")
    max_attempts = profile["edit"]["max_attempts"]
    if not 1 <= req.attempts <= max_attempts:
        raise IdentityError(f"attempts must be between 1 and {max_attempts}", param="attempts")
    if req.pooling not in likeness.POOLINGS:
        raise IdentityError(f"pooling must be one of {', '.join(likeness.POOLINGS)}", param="pooling")
    if req.refine not in ("off", "auto", "all"):
        raise IdentityError("refine must be off, auto or all", param="refine")
    if req.pose_policy not in ("likeness", "as_written"):
        raise IdentityError("pose_policy must be likeness or as_written", param="pose_policy")
    _emit(req, "resolve", 0.0)
    warnings: list[dict[str, str]] = []
    people = await resolve_people(req, deps, warnings=warnings)
    steered, pose_warnings = steer_prompt(req.prompt, req.pose_policy, profile=profile)
    warnings.extend(pose_warnings)
    prompt = build_prompt(
        steered, people, photo_as_canvas=req.photo_as_canvas, only_listed_people=req.only_listed_people,
        profile=profile,
    )

    uploads: dict[str, bytes] = {}
    slot = 0
    if req.photo_as_canvas:
        uploads[image_nodes[slot]] = req.photos[0]
        slot += 1
    for rp in people:
        for head in rp.heads:
            if slot >= min(len(image_nodes), profile["max_image_slots"]):
                raise IdentityError(
                    f"too many reference images ({slot + 1}+); lower max_refs_per_person or the number of people",
                    param="people",
                )
            uploads[image_nodes[slot]] = head
            slot += 1
    resolution = req.resolution if req.resolution is not None else auto_resolution(slot, profile=profile)
    _emit(req, "resolve", 0.05, people=len(people), images=slot)

    best: tuple[tuple[float, ...], bytes, dict[str, Any], int] | None = None
    attempts: list[dict[str, Any]] = []
    compose_end = 0.6 if req.refine != "off" else 0.95
    for index in range(req.attempts):
        _emit(req, "compose", 0.05 + (compose_end - 0.05) * index / req.attempts, attempt=index + 1)
        seed = req.seed + index
        graph = prepare_workflow(
            template,
            image_nodes=image_nodes,
            used_images=slot,
            prompt_node=prompt_node,
            seed_node=seed_node,
            prompt=prompt,
            seed=seed,
            resolution=resolution,
            steps=req.steps,
            cfg=req.cfg,
        )
        image = await deps.run_workflow(graph, uploads)
        rules = profile["recogniser"]
        candidate = await _faces(deps, image, rules)
        report = likeness.check_likeness(
            [rp.person for rp in people], candidate, models=_models(deps, rules), recogniser=rules,
            thresholds=req.thresholds,
            allow_extra_faces=not req.only_listed_people, pooling=req.pooling,
        )
        key = likeness.rank_key(
            report, penalise_extra_faces=req.only_listed_people, want_facing=req.facing_each_other
        )
        attempts.append({
            "attempt": index + 1,
            "seed": seed,
            "status": report["overall"]["status"],
            "min_score": report["overall"]["min_score"],
            "extra_faces": report["overall"]["extra_faces"],
            "facing_each_other": report["overall"]["facing_each_other"],
            "scores": {p["label"]: (p["match"] or {}).get("score") for p in report["people"]},
        })
        if best is None or key > best[0]:
            best = (key, image, report, index)
        done = report["overall"]["all_meet_threshold"] and (
            not req.facing_each_other or report["overall"]["facing_each_other"]
        )
        if req.stop_when_pass and done:
            break
    assert best is not None
    for number, item in enumerate(attempts):
        item["selected"] = number == best[3]
    final_image, final_report = best[1], best[2]

    final_image, final_report, refinements = await refine_people(
        req, deps, people, final_image, final_report,
        template=template, image_nodes=image_nodes, prompt_node=prompt_node, seed_node=seed_node,
        resolution=resolution, progress_range=(compose_end, 0.97),
    )
    for entry in final_report["people"]:
        pose = (entry.get("match") or {}).get("yaw")
        if pose is not None and abs(pose) > likeness.PROFILE_YAW:
            warnings.append({
                "code": "profile_result",
                "param": entry["label"],
                "message": f"{entry['label']} is in near-profile in the result; likeness is less reliable there.",
            })
    _emit(req, "done", 1.0)
    return SceneResult(
        image=final_image,
        report=final_report,
        attempts=attempts,
        people=[
            {
                "label": rp.label,
                "photo": rp.primary_photo,
                "face_bbox": [round(v, 1) for v in rp.face_bbox],
                "reason": rp.reason,
                "age_estimate": rp.age,
                "reference_photos": len(rp.person.faces),
                "reference_photo_indices": [i for _, i in rp.sources_used],
                "reference_heads_sent": len(rp.heads),
                "reference_head_px": [list(Image.open(io.BytesIO(h)).size) for h in rp.heads],
            }
            for rp in people
        ],
        seconds=round(time.monotonic() - started, 1),
        refinements=refinements,
        warnings=warnings,
        prompt_used=prompt,
    )
