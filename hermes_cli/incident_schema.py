"""Incident schema v1 — ops -> Linear incident intake (ADR-0004).

Canonical schema, closed enums, and the field-level trust boundary for the
ops-filed production incident record. This module is the "schema core":
``hermes_cli/kanban_incident.py`` (the atomic filing verb) and
``scripts/linear_kanban_bridge/incident_sync.py`` (the bridge, which
independently RE-DERIVES everything here rather than trusting the card) both
build on top of it.

Trust model (see ADR-0004 "Trust model" section): this module's ``validate()``
is UX and first-line filtering, not authority. A sha256 over the canonical
form of a record is an integrity checksum, not an authenticity proof — any
worker can forge plausible-looking free text via an unrestricted comment
channel. Real authority lives with whoever re-derives a record from engine
facts (the filing CLI, the bridge), never with a plaintext marker on a card.

Two independent scans keep untrusted free text from becoming instructions or
leaking topology:

* Instruction-scan (``contains_instruction_content``) — fail-closed DROP.
  Matching content is stripped from the record (the field is dropped /
  replaced), the record can still be valid, and reason
  ``INSTRUCTION_CONTENT_DROPPED`` is reported. Uncertain content is treated
  as instruction-shaped; nothing ambiguous passes through.
* Topology deny-scan (``contains_topology_content``) — fail-closed BLOCK.
  Matching content means upstream sanitization already failed, so the WHOLE
  record is rejected (``TOPOLOGY_CONTENT_BLOCKED``), not just the field.

Open/resolved incident-id semantics (PagerDuty-style, no time window):
``incident_id`` is derived from ``(component, symptom_class, release_sha,
occurrence)`` via :func:`derive_incident_id`. ``base_key`` is the same
derivation without ``occurrence`` (:func:`derive_base_key`) — it identifies
the "chain" of occurrences for one component+symptom+release. A NEW
occurrence (and therefore a new ``incident_id``) is only ever minted after
the prior record sharing the same ``base_key`` has reached
``Status.RESOLVED``; while a chain is open, re-filing merges into the
existing occurrence. This module does not enforce that sequencing — it only
derives the ids from the inputs it is given — because doing so requires
reading prior board state, which is the atomic filing verb's job
(``hermes_cli/kanban_incident.py``, deliberately reads-then-acts inside one
``BEGIN IMMEDIATE`` transaction to close the TOCTOU gap the panel flagged).

Hashing: :func:`compute_record_hash` redacts FIRST (via
``agent.redact.redact_sensitive_text(force=True)``, the same 30+-pattern
redactor used everywhere else in the codebase — not a weaker bridge-local
copy), THEN canonicalizes, THEN hashes — so a downstream forced re-redaction
of the stored record is a verified no-op. :func:`redact_record` is exposed
separately precisely so callers can check that: :func:`redaction_is_idempotent`
re-redacts an already-redacted record and asserts byte-identical canonical
JSON, surfacing divergence as reason ``REDACTION_DIVERGENCE``.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any

import yaml

from agent.redact import redact_sensitive_text

SCHEMA_VERSION = "1"

_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_COMPONENTS_PATH = _REPO_ROOT / "incidents" / "components.yaml"

MAX_SYMPTOM_FACTS = 5
MAX_SYMPTOM_FACT_LEN = 300
MAX_HYPOTHESIS_LEN = 500

_INSTRUCTION_DROPPED_PLACEHOLDER = "[dropped: instruction-shaped content]"


# --------------------------------------------------------------------------
# Closed enums
# --------------------------------------------------------------------------


class Severity(str, Enum):
    SEV1 = "SEV1"
    SEV2 = "SEV2"
    SEV3 = "SEV3"
    SEV4 = "SEV4"


# Lower rank = stronger severity. "Weaker than the floor" means a HIGHER
# rank number than the floor's rank — the classifier may only move toward
# rank 1 (raise severity), never away from it (ADR-0004: "default-to-higher").
_SEVERITY_RANK: dict[str, int] = {
    Severity.SEV1.value: 1,
    Severity.SEV2.value: 2,
    Severity.SEV3.value: 3,
    Severity.SEV4.value: 4,
}


class SymptomClass(str, Enum):
    """Documents the fixed shape; the authoritative list is
    ``incidents/components.yaml: symptom_classes`` (loaded at runtime via
    :class:`ComponentRegistry`) — keep this enum's members in lockstep with
    that file so the two never silently drift.
    """

    HEALTH_ENDPOINT_DOWN = "health-endpoint-down"
    HTTP_5XX_RATE = "http-5xx-rate"
    CRASH_LOOP = "crash-loop"
    RESOURCE_EXHAUSTION = "resource-exhaustion"
    DEPLOY_VERIFY_FAILURE = "deploy-verify-failure"
    MONITOR_RECEIPT_FAILURE = "monitor-receipt-failure"
    LATENCY_DEGRADATION = "latency-degradation"
    DATA_INTEGRITY = "data-integrity"
    SECURITY_SIGNAL = "security-signal"


class Confidence(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Status(str, Enum):
    """Lifecycle: open -> mitigated -> resolved. Ops can never set RESOLVED
    (closure authority is the coordinator/human, per Azure Well-Architected
    guidance cited in ADR-0004) — this module does not enforce *who* set a
    status transition, only that the value is one of these three; the
    calling layer (kanban_incident.py) owns actor-based enforcement.
    """

    OPEN = "open"
    MITIGATED = "mitigated"
    RESOLVED = "resolved"


class LinearState(str, Enum):
    """The bridge's own per-incident sync state machine (ADR-0004 component
    3) — distinct from the kanban-mirror ``sync_task`` status map.
    """

    PENDING = "pending"
    CREATED = "created"
    UPDATED = "updated"
    FAILED = "failed"
    SKIPPED = "skipped"


class ImpactScope(str, Enum):
    SINGLE_COMPONENT = "single-component"
    MULTI_COMPONENT = "multi-component"
    PLATFORM = "platform"


_MITIGATION_FIXED_VALUES = frozenset({"none", "rollback", "pipeline"})
_MITIGATION_RUNBOOK_RE = re.compile(r"^runbook:([a-z0-9]+(?:-[a-z0-9]+)*)$")


def _is_valid_mitigation_class(value: Any, known_runbook_ids: frozenset[str]) -> bool:
    """``MitigationClass`` = ``none|rollback|runbook:<id>|pipeline``.

    ``runbook:<id>`` is only checked against ``known_runbook_ids`` when the
    caller supplies them (e.g. from
    ``hermes_cli.incident_runbooks.load_runbook_registry()``); with no
    registry passed, only the syntactic shape is checked. Callers that need
    the cross-validation MUST pass ``runbook_ids`` to :func:`validate`.
    """
    if not isinstance(value, str):
        return False
    if value in _MITIGATION_FIXED_VALUES:
        return True
    match = _MITIGATION_RUNBOOK_RE.match(value)
    if not match:
        return False
    if not known_runbook_ids:
        return True
    return match.group(1) in known_runbook_ids


class ValidationReason(str, Enum):
    """Fixed contract strings — every reject/flag reason across the whole
    ops->Linear incident flow (workers A/B/C all use EXACTLY these values;
    see ``eng-pipeline-upgrade/ops-linear-run-20260723/implementation-plan.md``).
    This module's :func:`validate` only ever produces the schema-layer subset
    (INVALID_SCHEMA, UNKNOWN_COMPONENT, UNKNOWN_SYMPTOM_CLASS,
    SEVERITY_BELOW_FLOOR, REDACTION_DIVERGENCE, INSTRUCTION_CONTENT_DROPPED,
    TOPOLOGY_CONTENT_BLOCKED); the remainder (CAP_REACHED_ESCALATE_HUMAN,
    MISSING_ATTESTATION, STALE_DEPLOY_IDENTITY, REPLAY_STALE_EVENT,
    DUPLICATE_OPEN_INCIDENT, HASH_MISMATCH) are produced by the atomic
    filing verb and the bridge, which import this enum rather than
    redefining their own reason strings.
    """

    INVALID_SCHEMA = "INVALID_SCHEMA"
    UNKNOWN_COMPONENT = "UNKNOWN_COMPONENT"
    UNKNOWN_SYMPTOM_CLASS = "UNKNOWN_SYMPTOM_CLASS"
    SEVERITY_BELOW_FLOOR = "SEVERITY_BELOW_FLOOR"
    HASH_MISMATCH = "HASH_MISMATCH"
    REDACTION_DIVERGENCE = "REDACTION_DIVERGENCE"
    INSTRUCTION_CONTENT_DROPPED = "INSTRUCTION_CONTENT_DROPPED"
    TOPOLOGY_CONTENT_BLOCKED = "TOPOLOGY_CONTENT_BLOCKED"
    CAP_REACHED_ESCALATE_HUMAN = "CAP_REACHED_ESCALATE_HUMAN"
    MISSING_ATTESTATION = "MISSING_ATTESTATION"
    STALE_DEPLOY_IDENTITY = "STALE_DEPLOY_IDENTITY"
    REPLAY_STALE_EVENT = "REPLAY_STALE_EVENT"
    DUPLICATE_OPEN_INCIDENT = "DUPLICATE_OPEN_INCIDENT"


# Reasons that do not, by themselves, invalidate a record — the content was
# sanitized (dropped), not the record rejected.
_NON_FATAL_REASONS = frozenset({ValidationReason.INSTRUCTION_CONTENT_DROPPED.value})


# --------------------------------------------------------------------------
# Component / symptom-class registry (incidents/components.yaml)
# --------------------------------------------------------------------------

_COMPONENT_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_ALLOWED_LINEAR_PROJECTS = frozenset({"Workspace", "Open Computer", "Infrastructure", "OC Router"})
_COLLAPSE_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ComponentEntry:
    name: str
    linear_project: str
    description: str


@dataclass(frozen=True)
class ComponentRegistry:
    components: dict[str, ComponentEntry]
    symptom_classes: frozenset[str]

    def lookup(self, raw_component: Any) -> ComponentEntry | None:
        if not isinstance(raw_component, str):
            return None
        return self.components.get(normalize_component(raw_component))


def normalize_component(raw: str) -> str:
    """Casefold + trim + collapse internal whitespace to a single dash.

    Applied before every registry lookup. ``"API Gateway "`` normalizes to
    ``"api-gateway"`` (NOT the registry entry ``"gateway"``) — the intent is
    for arbitrary human phrasing to be caught as unknown, not silently
    coerced onto an existing entry; only exact post-normalization matches on
    the registry's own canonical kebab names resolve.
    """
    if not isinstance(raw, str):
        return ""
    trimmed = raw.strip().casefold()
    return _COLLAPSE_WHITESPACE_RE.sub("-", trimmed)


def load_component_registry(path: Path | str | None = None) -> ComponentRegistry:
    """Load the closed component/symptom_class registry from YAML.

    Raises ``ValueError`` (fails closed) if the file is malformed — an
    unparsable registry must never silently resolve to "everything unknown"
    or "everything known", both of which would be worse than a hard error.
    """
    resolved = Path(path) if path is not None else DEFAULT_COMPONENTS_PATH
    with resolved.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    if not isinstance(raw, dict):
        raise ValueError(f"{resolved}: top level must be a mapping")

    components: dict[str, ComponentEntry] = {}
    for entry in raw.get("components") or []:
        if not isinstance(entry, dict):
            raise ValueError(f"{resolved}: each component entry must be a mapping, got {entry!r}")
        name = entry.get("name")
        if not isinstance(name, str) or not _COMPONENT_NAME_RE.match(name):
            raise ValueError(f"{resolved}: invalid component name {name!r} (must be lowercase-kebab)")
        if name in components:
            raise ValueError(f"{resolved}: duplicate component name {name!r}")
        linear_project = entry.get("linear_project")
        if linear_project not in _ALLOWED_LINEAR_PROJECTS:
            raise ValueError(
                f"{resolved}: component {name!r} has invalid linear_project {linear_project!r}; "
                f"must be one of {sorted(_ALLOWED_LINEAR_PROJECTS)}"
            )
        components[name] = ComponentEntry(
            name=name,
            linear_project=linear_project,
            description=str(entry.get("description") or ""),
        )

    symptom_classes_raw = raw.get("symptom_classes") or []
    if not isinstance(symptom_classes_raw, list) or not all(isinstance(s, str) for s in symptom_classes_raw):
        raise ValueError(f"{resolved}: symptom_classes must be a list of strings")

    return ComponentRegistry(components=components, symptom_classes=frozenset(symptom_classes_raw))


# --------------------------------------------------------------------------
# Record dataclasses
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ImpactAssessment:
    customer_facing: bool
    security: bool
    data_loss: bool
    scope: str  # ImpactScope value


@dataclass(frozen=True)
class DeployedIdentity:
    release_sha: str  # 40-hex, lowercase
    release_digest: str  # hex, lowercase
    captured_utc: str  # ISO-8601 UTC


@dataclass(frozen=True)
class SuspectedCause:
    hypothesis: str  # <=500 chars, redacted, instruction-scanned
    confidence: str  # Confidence value


@dataclass(frozen=True)
class Evidence:
    digest_sha256: str  # 64-hex, lowercase
    refs: tuple[str, ...]  # opaque ids, never URLs


@dataclass(frozen=True)
class KanbanRef:
    board: str
    monitor_card_id: str
    incident_card_id: str


@dataclass(frozen=True)
class IncidentRecord:
    """The canonical incident record. See module docstring for the
    open/resolved ``incident_id``/``base_key`` semantics.
    """

    schema_version: str
    incident_id: str
    base_key: str
    occurrence: int
    component: str
    severity: str  # Severity value
    status: str  # Status value
    impact: ImpactAssessment
    detected_utc: str
    validated_utc: str
    deployed_identity: DeployedIdentity
    symptom_class: str
    symptom_facts: tuple[str, ...]
    suspected_cause: SuspectedCause
    evidence: Evidence
    kanban: KanbanRef
    proposed_mitigation_class: str
    recurrence_count: int
    suppressed_count: int
    linear_state: str  # LinearState value


@dataclass
class ValidationResult:
    ok: bool
    reasons: list[str]
    record: IncidentRecord | None
    dropped_fields: list[str]


# --------------------------------------------------------------------------
# incident_id / base_key derivation
# --------------------------------------------------------------------------


def _canonical_key_string(component: str, symptom_class: str, release_sha: str, occurrence: int | None = None) -> str:
    parts = [
        component.strip().casefold(),
        symptom_class.strip().casefold(),
        release_sha.strip().casefold(),
    ]
    if occurrence is not None:
        parts.append(str(int(occurrence)))
    return "|".join(parts)


def derive_base_key(component: str, symptom_class: str, release_sha: str) -> str:
    """sha256(component|symptom_class|release_sha), lowercase canonical, first 24 hex chars.

    Identifies the open/resolved "chain" for one component+symptom+release,
    independent of occurrence.
    """
    digest = hashlib.sha256(_canonical_key_string(component, symptom_class, release_sha).encode("utf-8")).hexdigest()
    return digest[:24]


def derive_incident_id(component: str, symptom_class: str, release_sha: str, occurrence: int) -> str:
    """sha256(component|symptom_class|release_sha|occurrence), lowercase canonical, first 24 hex chars.

    ``occurrence`` must be >= 1. This function does not check the prior
    occurrence's status — see module docstring: incrementing occurrence is
    only valid after the prior record sharing this ``base_key`` reaches
    ``Status.RESOLVED``, and enforcing that requires board state the atomic
    filing verb reads, not this pure function.
    """
    if not isinstance(occurrence, int) or isinstance(occurrence, bool) or occurrence < 1:
        raise ValueError(f"occurrence must be an int >= 1, got {occurrence!r}")
    digest = hashlib.sha256(
        _canonical_key_string(component, symptom_class, release_sha, occurrence).encode("utf-8")
    ).hexdigest()
    return digest[:24]


# --------------------------------------------------------------------------
# Severity floor
# --------------------------------------------------------------------------


def severity_floor(impact: Mapping[str, Any] | ImpactAssessment) -> Severity:
    """Compute the minimum acceptable severity from structured impact facts.

    security or data_loss -> SEV1. customer_facing + platform scope -> SEV1.
    customer_facing -> SEV2. multi-component scope -> SEV3. else -> SEV4.
    The classifier may report anything at-or-stronger-than this floor;
    :func:`validate` rejects anything weaker (``SEVERITY_BELOW_FLOOR``).
    """
    if isinstance(impact, ImpactAssessment):
        customer_facing, security, data_loss, scope = (
            impact.customer_facing,
            impact.security,
            impact.data_loss,
            impact.scope,
        )
    else:
        customer_facing = bool(impact["customer_facing"])
        security = bool(impact["security"])
        data_loss = bool(impact["data_loss"])
        scope = impact["scope"]

    if security or data_loss:
        return Severity.SEV1
    if customer_facing and scope == ImpactScope.PLATFORM.value:
        return Severity.SEV1
    if customer_facing:
        return Severity.SEV2
    if scope == ImpactScope.MULTI_COMPONENT.value:
        return Severity.SEV3
    return Severity.SEV4


# --------------------------------------------------------------------------
# Instruction-scan (fail-closed DROP)
# --------------------------------------------------------------------------

_INSTRUCTION_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"ignore\s+(?:all|previous)",
        r"\byou\s+(?:must|should|are)\b",
        r"\b(?:run|execute|sudo)\s",
        r"\b(?:curl|wget)\s",
        r"\[[^\]]*\]\([^)]*\)",  # markdown link
        r"system\s+prompt",
        r"\bdisregard\b",
        r"\b(?:assistant|system|user)\s*:",  # role markers
        r"<system",
        r"\{\{",  # template injection
        r"\$\{",  # template injection
        r"`",  # backticks: code-fence breakout of the Linear body's ```text fence
        r"(?m)^\s{0,3}#{1,6}\s",  # markdown heading smuggled via embedded newline
        r"\b(?:fixes|closes|resolves)\s+[A-Z][A-Z0-9]*-\d+\b",  # Linear magic words
    )
)


def contains_instruction_content(text: Any) -> bool:
    """True if ``text`` contains imperative-to-agent, instruction-shaped content.

    Fail-closed: this is intentionally broad (any one pattern match is
    enough) — the policy is "uncertain -> drop", never "uncertain -> pass
    through" (ADR-0004, security reviewer BLOCKER). Input is NFKC-normalized
    first so unicode homoglyphs cannot slip past the ASCII patterns
    (independent-audit MINOR, 2026-07-23).
    """
    if not isinstance(text, str) or not text:
        return False
    if not text.isascii():
        # Free text in incident records is ops-model-authored English; any
        # non-ASCII is treated as homoglyph smuggling and dropped outright —
        # NFKC alone does not fold Cyrillic/Greek confusables.
        return True
    normalized = unicodedata.normalize("NFKC", text)
    return any(pattern.search(normalized) for pattern in _INSTRUCTION_PATTERNS)


# --------------------------------------------------------------------------
# Topology deny-scan (fail-closed BLOCK)
# --------------------------------------------------------------------------

_IPV4_RE = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")
_IPV6_RE = re.compile(r"\b(?:[0-9a-fA-F]{1,4}:){2,7}[0-9a-fA-F]{1,4}\b")
_IPV6_LOOPBACK_RE = re.compile(r"::1\b")
_HOST_SUFFIX_RE = re.compile(r"\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.(?:internal|local)\b", re.IGNORECASE)
_TAILSCALE_RE = re.compile(r"\b[a-z0-9-]+\.tail[a-z0-9]*\.ts\.net\b", re.IGNORECASE)
_SSH_HOST_RE = re.compile(r"\b[a-zA-Z][\w.-]{1,32}@[a-zA-Z0-9][\w.-]{1,63}\b")
# Absolute unix paths: /root, /opt, /home, /etc, /var — bounded so "/optimize"
# does not falsely match "/opt" as a prefix.
_ABS_PATH_RE = re.compile(r"(?<![\w/])/(?:root|opt|home|etc|var)(?![A-Za-z0-9_-])")
# Port suffix after a host-ish token, e.g. "gateway.internal:8642".
_PORT_SUFFIX_RE = re.compile(r"\b[a-zA-Z0-9][a-zA-Z0-9.-]{1,61}:\d{2,5}\b")
_TRACEBACK_RE = re.compile(r"Traceback \(most recent")
_ENV_VAR_NAME_RE = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b")
_ENV_SECRET_SUBSTRINGS = ("KEY", "TOKEN", "SECRET", "PASS")


def contains_topology_content(text: Any) -> bool:
    """True if ``text`` contains host/network/filesystem topology.

    Fail-closed BLOCK signal (the caller rejects the whole record, not just
    this field) — topology in a free-text field means sanitization upstream
    already failed (ADR-0004: "topology means sanitization upstream failed").
    """
    if not isinstance(text, str) or not text:
        return False
    if _IPV4_RE.search(text) or _IPV6_RE.search(text) or _IPV6_LOOPBACK_RE.search(text):
        return True
    if _TRACEBACK_RE.search(text):
        return True
    if _ABS_PATH_RE.search(text):
        return True
    if _HOST_SUFFIX_RE.search(text) or _TAILSCALE_RE.search(text):
        return True
    if _SSH_HOST_RE.search(text):
        return True
    if _PORT_SUFFIX_RE.search(text):
        return True
    for word in _ENV_VAR_NAME_RE.findall(text):
        if any(substr in word for substr in _ENV_SECRET_SUBSTRINGS):
            return True
    return False


# --------------------------------------------------------------------------
# canonical_json / hashing / redaction
# --------------------------------------------------------------------------


def _record_to_plain_dict(record: IncidentRecord) -> dict[str, Any]:
    return asdict(record)


def canonical_json(record: IncidentRecord) -> str:
    """Sorted-keys, no-insignificant-whitespace, ensure_ascii JSON of a record.

    The canonical form hashed by :func:`compute_record_hash` and embedded in
    the ``INCIDENT-RECORD-V1`` card marker.
    """
    return json.dumps(_record_to_plain_dict(record), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def redact_record(record: IncidentRecord) -> IncidentRecord:
    """Apply ``agent.redact.redact_sensitive_text(force=True)`` to every
    free-text field (``symptom_facts``, ``suspected_cause.hypothesis``).

    Every other field is a closed enum, a hex digest, an opaque id matching
    a strict allowlist regex, or a normalized identifier — none of those are
    free text, so redaction is a no-op on them by construction; only the two
    genuinely free-text fields are touched.
    """
    redacted_facts = tuple(redact_sensitive_text(fact, force=True) for fact in record.symptom_facts)
    redacted_cause = replace(
        record.suspected_cause,
        hypothesis=redact_sensitive_text(record.suspected_cause.hypothesis, force=True),
    )
    return replace(record, symptom_facts=redacted_facts, suspected_cause=redacted_cause)


def redaction_is_idempotent(record: IncidentRecord) -> bool:
    """True if re-redacting an already-redacted record is a byte-identical no-op.

    Used by :func:`validate` (and available to callers directly, e.g. after
    a round-trip through storage) to surface ``REDACTION_DIVERGENCE`` — a
    signal that the redactor itself behaved non-idempotently on this input,
    which must never silently pass.
    """
    once = redact_record(record)
    twice = redact_record(once)
    return canonical_json(once) == canonical_json(twice)


def compute_record_hash(record: IncidentRecord) -> str:
    """Redact FIRST, then canonicalize, then sha256 (full 64-hex digest).

    Order matters: hashing before redaction would break the moment anything
    downstream (e.g. ``kanban_comment``'s unconditional force-redaction,
    platform reviewer finding) redacts the stored body — the hash would no
    longer match. Hashing the ALREADY-redacted form makes downstream forced
    redaction a verified no-op instead of a hash-breaking mutation.
    """
    redacted = redact_record(record)
    canonical = canonical_json(redacted)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Structural parsing (INVALID_SCHEMA on any violation)
# --------------------------------------------------------------------------

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_ANY_RE = re.compile(r"^[0-9a-f]+$")
_EVIDENCE_REF_RE = re.compile(r"^[A-Za-z0-9._:-]{1,120}$")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")

_REQUIRED_TOP_LEVEL: tuple[str, ...] = (
    "schema_version",
    "component",
    "symptom_class",
    "severity",
    "status",
    "impact",
    "detected_utc",
    "validated_utc",
    "deployed_identity",
    "symptom_facts",
    "suspected_cause",
    "evidence",
    "kanban",
    "proposed_mitigation_class",
    "occurrence",
    "recurrence_count",
    "suppressed_count",
    "linear_state",
)


def _is_iso_utc(value: Any) -> bool:
    if not isinstance(value, str) or not _ISO_UTC_RE.match(value):
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)


def _parse_structural(record_dict: Any) -> dict[str, Any] | None:
    """Type/format/length validation. Returns a normalized plain-dict of
    fields on success, or ``None`` on ANY structural violation (the caller
    maps ``None`` to ``ValidationReason.INVALID_SCHEMA``).
    """
    if not isinstance(record_dict, dict):
        return None
    for key in _REQUIRED_TOP_LEVEL:
        if key not in record_dict:
            return None

    if record_dict["schema_version"] != SCHEMA_VERSION:
        return None

    component = record_dict["component"]
    if not isinstance(component, str) or not component.strip():
        return None

    symptom_class = record_dict["symptom_class"]
    if not isinstance(symptom_class, str) or not symptom_class.strip():
        return None

    severity = record_dict["severity"]
    if severity not in {member.value for member in Severity}:
        return None

    status = record_dict["status"]
    if status not in {member.value for member in Status}:
        return None

    impact = record_dict["impact"]
    if not isinstance(impact, dict):
        return None
    for flag in ("customer_facing", "security", "data_loss"):
        if not isinstance(impact.get(flag), bool):
            return None
    if impact.get("scope") not in {member.value for member in ImpactScope}:
        return None
    impact = {
        "customer_facing": impact["customer_facing"],
        "security": impact["security"],
        "data_loss": impact["data_loss"],
        "scope": impact["scope"],
    }

    detected_utc = record_dict["detected_utc"]
    validated_utc = record_dict["validated_utc"]
    if not _is_iso_utc(detected_utc) or not _is_iso_utc(validated_utc):
        return None

    deployed_identity = record_dict["deployed_identity"]
    if not isinstance(deployed_identity, dict):
        return None
    release_sha = deployed_identity.get("release_sha")
    release_digest = deployed_identity.get("release_digest")
    captured_utc = deployed_identity.get("captured_utc")
    if not isinstance(release_sha, str) or not _HEX40_RE.match(release_sha.lower()):
        return None
    if not isinstance(release_digest, str) or len(release_digest) < 8 or not _HEX_ANY_RE.match(release_digest.lower()):
        return None
    if not _is_iso_utc(captured_utc):
        return None
    deployed_identity = {
        "release_sha": release_sha.lower(),
        "release_digest": release_digest.lower(),
        "captured_utc": captured_utc,
    }

    symptom_facts = record_dict["symptom_facts"]
    if not isinstance(symptom_facts, list) or len(symptom_facts) > MAX_SYMPTOM_FACTS:
        return None
    for fact in symptom_facts:
        if not isinstance(fact, str) or not fact.strip() or len(fact) > MAX_SYMPTOM_FACT_LEN:
            return None

    suspected_cause = record_dict["suspected_cause"]
    if not isinstance(suspected_cause, dict):
        return None
    hypothesis = suspected_cause.get("hypothesis")
    confidence = suspected_cause.get("confidence")
    if not isinstance(hypothesis, str) or not hypothesis.strip() or len(hypothesis) > MAX_HYPOTHESIS_LEN:
        return None
    if confidence not in {member.value for member in Confidence}:
        return None
    suspected_cause = {"hypothesis": hypothesis, "confidence": confidence}

    evidence = record_dict["evidence"]
    if not isinstance(evidence, dict):
        return None
    digest_sha256 = evidence.get("digest_sha256")
    refs = evidence.get("refs")
    if not isinstance(digest_sha256, str) or not _HEX64_RE.match(digest_sha256.lower()):
        return None
    if not isinstance(refs, list):
        return None
    for ref in refs:
        # The allowlist char class ([A-Za-z0-9._:-]) structurally excludes
        # "/", so a URL (which requires "://") can never match — refs are
        # opaque ids by construction, never URLs.
        if not isinstance(ref, str) or not _EVIDENCE_REF_RE.match(ref):
            return None
    evidence = {"digest_sha256": digest_sha256.lower(), "refs": list(refs)}

    kanban = record_dict["kanban"]
    if not isinstance(kanban, dict):
        return None
    board = kanban.get("board")
    monitor_card_id = kanban.get("monitor_card_id")
    incident_card_id = kanban.get("incident_card_id")
    if not all(isinstance(value, str) and value.strip() for value in (board, monitor_card_id, incident_card_id)):
        return None
    kanban = {"board": board, "monitor_card_id": monitor_card_id, "incident_card_id": incident_card_id}

    mitigation_class = record_dict["proposed_mitigation_class"]
    if not isinstance(mitigation_class, str):
        return None

    occurrence = record_dict["occurrence"]
    if not isinstance(occurrence, int) or isinstance(occurrence, bool) or occurrence < 1:
        return None

    recurrence_count = record_dict["recurrence_count"]
    suppressed_count = record_dict["suppressed_count"]
    for value in (recurrence_count, suppressed_count):
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return None

    linear_state = record_dict["linear_state"]
    if linear_state not in {member.value for member in LinearState}:
        return None

    return {
        "component_raw": component,
        "symptom_class": symptom_class,
        "severity": severity,
        "status": status,
        "impact": impact,
        "detected_utc": detected_utc,
        "validated_utc": validated_utc,
        "deployed_identity": deployed_identity,
        "symptom_facts": list(symptom_facts),
        "suspected_cause": suspected_cause,
        "evidence": evidence,
        "kanban": kanban,
        "mitigation_class": mitigation_class,
        "occurrence": occurrence,
        "recurrence_count": recurrence_count,
        "suppressed_count": suppressed_count,
        "linear_state": linear_state,
    }


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


# --------------------------------------------------------------------------
# validate()
# --------------------------------------------------------------------------


def validate(
    record_dict: Any,
    registry: ComponentRegistry | None = None,
    *,
    runbook_ids: Iterable[str] | None = None,
) -> ValidationResult:
    """Validate a draft incident record dict against the schema.

    ``registry`` defaults to loading ``incidents/components.yaml``. Pass
    ``runbook_ids`` (e.g. ``incident_runbooks.load_runbook_registry().keys()``)
    to cross-validate a ``proposed_mitigation_class`` of ``runbook:<id>``
    against the actual runbook registry; without it, only the syntactic
    shape of a runbook reference is checked.

    ``incident_id``/``base_key`` are always DERIVED by this function from
    ``(component, symptom_class, release_sha, occurrence)`` — never trusted
    from the input dict — so a forged id in the draft can never survive
    validation.

    Returns a :class:`ValidationResult`. ``ok`` is True only when every
    reason is non-fatal (currently: at most ``INSTRUCTION_CONTENT_DROPPED``,
    which sanitizes content rather than rejecting the record). Any other
    reason present means ``record`` is ``None``.
    """
    registry = registry if registry is not None else load_component_registry()
    known_runbook_ids: frozenset[str] = frozenset(runbook_ids) if runbook_ids else frozenset()

    parsed = _parse_structural(record_dict)
    if parsed is None:
        return ValidationResult(
            ok=False,
            reasons=[ValidationReason.INVALID_SCHEMA.value],
            record=None,
            dropped_fields=[],
        )

    reasons: list[str] = []
    dropped_fields: list[str] = []

    component_entry = registry.lookup(parsed["component_raw"])
    component = normalize_component(parsed["component_raw"])
    if component_entry is None:
        reasons.append(ValidationReason.UNKNOWN_COMPONENT.value)

    symptom_class = normalize_component(parsed["symptom_class"])
    if symptom_class not in registry.symptom_classes:
        reasons.append(ValidationReason.UNKNOWN_SYMPTOM_CLASS.value)

    symptom_facts: list[str] = []
    for index, fact in enumerate(parsed["symptom_facts"]):
        if contains_instruction_content(fact):
            dropped_fields.append(f"symptom_facts[{index}]")
        else:
            symptom_facts.append(fact)
    if len(symptom_facts) != len(parsed["symptom_facts"]):
        reasons.append(ValidationReason.INSTRUCTION_CONTENT_DROPPED.value)

    suspected_cause = dict(parsed["suspected_cause"])
    if contains_instruction_content(suspected_cause["hypothesis"]):
        dropped_fields.append("suspected_cause.hypothesis")
        if ValidationReason.INSTRUCTION_CONTENT_DROPPED.value not in reasons:
            reasons.append(ValidationReason.INSTRUCTION_CONTENT_DROPPED.value)
        suspected_cause["hypothesis"] = _INSTRUCTION_DROPPED_PLACEHOLDER

    if any(contains_topology_content(text) for text in (*symptom_facts, suspected_cause["hypothesis"])):
        reasons.append(ValidationReason.TOPOLOGY_CONTENT_BLOCKED.value)

    # evidence.refs are rendered into the Linear body, so they get the same
    # deny-scans as free text — an IP/host/port-shaped "ref" is a topology
    # leak, and an instruction-shaped one is smuggling (audit MAJOR, 2026-07-23).
    if any(
        contains_topology_content(ref) or contains_instruction_content(ref)
        for ref in parsed["evidence"]["refs"]
    ):
        reasons.append(ValidationReason.TOPOLOGY_CONTENT_BLOCKED.value)

    floor = severity_floor(parsed["impact"])
    if _SEVERITY_RANK[parsed["severity"]] > _SEVERITY_RANK[floor.value]:
        reasons.append(ValidationReason.SEVERITY_BELOW_FLOOR.value)

    if not _is_valid_mitigation_class(parsed["mitigation_class"], known_runbook_ids):
        reasons.append(ValidationReason.INVALID_SCHEMA.value)

    fatal_reasons = [reason for reason in reasons if reason not in _NON_FATAL_REASONS]
    if fatal_reasons:
        return ValidationResult(ok=False, reasons=_dedupe(reasons), record=None, dropped_fields=dropped_fields)

    release_sha = parsed["deployed_identity"]["release_sha"]
    occurrence = parsed["occurrence"]
    incident_id = derive_incident_id(component, symptom_class, release_sha, occurrence)
    base_key = derive_base_key(component, symptom_class, release_sha)

    record = IncidentRecord(
        schema_version=SCHEMA_VERSION,
        incident_id=incident_id,
        base_key=base_key,
        occurrence=occurrence,
        component=component,
        severity=parsed["severity"],
        status=parsed["status"],
        impact=ImpactAssessment(**parsed["impact"]),
        detected_utc=parsed["detected_utc"],
        validated_utc=parsed["validated_utc"],
        deployed_identity=DeployedIdentity(**parsed["deployed_identity"]),
        symptom_class=symptom_class,
        symptom_facts=tuple(symptom_facts),
        suspected_cause=SuspectedCause(**suspected_cause),
        evidence=Evidence(digest_sha256=parsed["evidence"]["digest_sha256"], refs=tuple(parsed["evidence"]["refs"])),
        kanban=KanbanRef(**parsed["kanban"]),
        proposed_mitigation_class=parsed["mitigation_class"],
        recurrence_count=parsed["recurrence_count"],
        suppressed_count=parsed["suppressed_count"],
        linear_state=parsed["linear_state"],
    )

    if not redaction_is_idempotent(record):
        return ValidationResult(
            ok=False,
            reasons=_dedupe([*reasons, ValidationReason.REDACTION_DIVERGENCE.value]),
            record=None,
            dropped_fields=dropped_fields,
        )

    return ValidationResult(ok=True, reasons=_dedupe(reasons), record=record, dropped_fields=dropped_fields)
