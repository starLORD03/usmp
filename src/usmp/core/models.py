"""Core protocol models.

These models are the source of truth for the JSON Schemas published in ``spec/schemas/core/``.
Changing a field here changes the protocol: regenerate the schemas (``python -m usmp.core.schemas``)
and update ``spec/usmp-spec.md`` in the same pull request.
"""

from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PositiveInt,
    computed_field,
    model_validator,
)

from usmp.core.hashing import content_hash, project, usmp_id_for

# --- Shared field types ------------------------------------------------------------------------

Name = Annotated[
    str,
    Field(
        pattern=r"^[a-z][a-z0-9_]*$",
        max_length=64,
        description="Lower-case identifier: letters, digits and underscores; starts with a letter.",
    ),
]
UsmpId = Annotated[
    str,
    Field(
        pattern=r"^usmp:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        description="Stable item identifier, derived from the connector and native id it was "
        "first read from.",
    ),
]
Sha256 = Annotated[
    str,
    Field(pattern=r"^sha256:[0-9a-f]{64}$", description="SHA-256 digest, prefixed `sha256:`."),
]
FieldName = Annotated[str, Field(min_length=1, max_length=128)]


def _sorted_unique(values: list[str]) -> list[str]:
    return sorted(set(values))


FieldList = Annotated[list[FieldName], AfterValidator(_sorted_unique)]

ANY = "*"
"""Wildcard in capability manifests: any item type, or any field."""


def _wildcard_alone(values: list[str]) -> list[str]:
    if ANY in values and len(values) > 1:
        raise ValueError(f"{ANY!r} means every field and must be the only entry")
    return values


CapabilityFieldList = Annotated[FieldList, AfterValidator(_wildcard_alone)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- Items -------------------------------------------------------------------------------------


class SourceRef(_Model):
    """Where an item came from."""

    connector: Name
    native_id: str = Field(min_length=1, description="The provider's own identifier.")


class Item(_Model):
    """One record in a domain's canonical model, wrapped in the USMP envelope."""

    usmp_id: UsmpId
    domain: Name = Field(description="Domain, e.g. `calendar`.")
    type: Name = Field(description="Item type within the domain, e.g. `event`.")
    schema_version: PositiveInt = Field(description="Major version of the domain schema.")
    source: SourceRef
    parent: UsmpId | None = Field(
        default=None, description="`usmp_id` of the containing item, e.g. an event's calendar."
    )
    payload: dict[str, JsonValue] = Field(
        description="The item in the domain's canonical schema. Top-level keys are the "
        "*fields* used by capability manifests and verification."
    )
    extensions: dict[Name, dict[str, JsonValue]] = Field(
        default_factory=dict,
        description="Provider-specific data keyed by connector name. Not hashed or verified.",
    )
    content_hash: Sha256 = Field(
        description="Hash of `domain`, `type`, `schema_version` and `payload`."
    )

    @classmethod
    def create(
        cls,
        *,
        connector: str,
        native_id: str,
        domain: str,
        type: str,
        schema_version: int,
        payload: Mapping[str, Any],
        parent: str | None = None,
        extensions: Mapping[str, Mapping[str, Any]] | None = None,
        usmp_id: str | None = None,
    ) -> Self:
        """Build an item, deriving ``usmp_id`` (unless given) and ``content_hash``."""
        return cls(
            usmp_id=usmp_id or usmp_id_for(connector, native_id),
            domain=domain,
            type=type,
            schema_version=schema_version,
            source=SourceRef(connector=connector, native_id=native_id),
            parent=parent,
            payload=dict(payload),
            extensions={k: dict(v) for k, v in (extensions or {}).items()},
            content_hash=content_hash(
                domain=domain, type=type, schema_version=schema_version, payload=payload
            ),
        )

    @model_validator(mode="after")
    def _check_content_hash(self) -> Self:
        expected = content_hash(
            domain=self.domain,
            type=self.type,
            schema_version=self.schema_version,
            payload=self.payload,
        )
        if self.content_hash != expected:
            raise ValueError(
                f"content_hash does not match payload (expected {expected}); "
                "the item was modified or corrupted"
            )
        return self

    def projected_hash(self, fields: list[str] | set[str] | frozenset[str]) -> str:
        """Hash of this item restricted to ``fields``: used to compare comparable fields only."""
        return content_hash(
            domain=self.domain,
            type=self.type,
            schema_version=self.schema_version,
            payload=project(self.payload, fields),
        )


# --- Losses ------------------------------------------------------------------------------------


class LossReason(StrEnum):
    UNSUPPORTED_BY_CANONICAL = "unsupported_by_canonical"
    """The source has data the canonical model cannot represent."""
    UNSUPPORTED_BY_TARGET = "unsupported_by_target"
    """The target connector cannot write this field."""
    NOT_READABLE_BY_TARGET = "not_readable_by_target"
    """The target can write the field but not read it back, so it cannot be verified."""
    VALUE_CONVERTED = "value_converted"
    """The value was kept but changed form, e.g. rounded or reformatted."""


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class LossRecord(_Model):
    """A field of an item that will not arrive (or not arrive unchanged) at the target."""

    usmp_id: UsmpId
    field: str = Field(min_length=1, description="Top-level payload field, or a provider field.")
    reason: LossReason
    severity: Severity = Severity.WARNING
    stage: Literal["export", "plan", "import"]
    detail: str = ""


class DataWarning(_Model):
    """Something odd in the source data that a person should look at.

    The item is still migrated exactly as it is: a warning is neither a loss nor an error.
    """

    usmp_id: UsmpId
    field: str = Field(min_length=1, description="Top-level payload field the warning is about.")
    detail: str = Field(min_length=1, description="What looks wrong, in plain words.")
    hint: str | None = Field(
        default=None,
        description="Where to find the item, such as its start time. Never its title or notes.",
    )


# --- Capabilities ------------------------------------------------------------------------------


class TypeCapability(_Model):
    type: Name | Literal["*"] = Field(description="Item type, or `*` for any type.")
    read_fields: CapabilityFieldList = Field(
        default_factory=list,
        description='Payload fields this connector can read; `["*"]` means every field.',
    )
    write_fields: CapabilityFieldList = Field(
        default_factory=list,
        description='Payload fields this connector can write; `["*"]` means every field.',
    )

    def readable(self, fields: Iterable[str]) -> set[str]:
        """The subset of ``fields`` this connector can read."""
        return set(fields) if ANY in self.read_fields else set(fields) & set(self.read_fields)

    def writable(self, fields: Iterable[str]) -> set[str]:
        """The subset of ``fields`` this connector can write."""
        return set(fields) if ANY in self.write_fields else set(fields) & set(self.write_fields)


class DomainCapability(_Model):
    domain: Name
    schema_version: PositiveInt
    types: list[TypeCapability]

    @model_validator(mode="after")
    def _unique_types(self) -> Self:
        names = [t.type for t in self.types]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate types in domain {self.domain!r}: {names}")
        return self


class CapabilityManifest(_Model):
    """What a connector can read and write."""

    connector: Name
    display_name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    domains: list[DomainCapability]

    @model_validator(mode="after")
    def _unique_domains(self) -> Self:
        names = [d.domain for d in self.domains]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate domains: {names}")
        return self

    def domain(self, domain: str) -> DomainCapability | None:
        return next((d for d in self.domains if d.domain == domain), None)

    def type_capability(self, domain: str, type: str) -> TypeCapability | None:
        """Capability for ``type`` in ``domain``; an exact match wins over a ``*`` entry."""
        cap = self.domain(domain)
        if cap is None:
            return None
        exact = next((t for t in cap.types if t.type == type), None)
        return exact or next((t for t in cap.types if t.type == ANY), None)

    def can_read(self, domain: str) -> bool:
        cap = self.domain(domain)
        return bool(cap and any(t.read_fields for t in cap.types))

    def can_write(self, domain: str) -> bool:
        cap = self.domain(domain)
        return bool(cap and any(t.write_fields for t in cap.types))


# --- Bundle manifest ---------------------------------------------------------------------------


class ToolInfo(_Model):
    name: str = "usmp"
    version: str


class ConnectorInfo(_Model):
    connector: Name
    display_name: str
    label: str | None = Field(
        default=None,
        description="Human label for the account or location, e.g. `work calendar`. "
        "Must never contain credentials.",
    )


class TypeCount(_Model):
    domain: Name
    type: Name
    count: int = Field(ge=0)


class BundleManifest(_Model):
    """`manifest.json` at the root of a `.usmp` bundle."""

    format: Literal["usmp-bundle"] = "usmp-bundle"
    format_version: Literal[1] = 1
    created_at: AwareDatetime
    tool: ToolInfo
    source: ConnectorInfo
    capabilities: CapabilityManifest = Field(description="The source connector's capabilities.")
    counts: list[TypeCount]
    items_sha256: Sha256 = Field(description="Hash of the exact bytes of `items.jsonl`.")
    losses: int = Field(ge=0, description="Number of records in `losses.json`.")
    raw_entries: int = Field(ge=0, description="Number of files under `raw/`.")


# --- Verification report -----------------------------------------------------------------------


class ItemStatus(StrEnum):
    VERIFIED = "verified"
    VERIFIED_WITH_DECLARED_LOSS = "verified_with_declared_loss"
    MISMATCH = "mismatch"
    MISSING = "missing"


class ItemResult(_Model):
    usmp_id: UsmpId
    type: Name
    status: ItemStatus
    target_native_id: str | None = None
    compared_fields: FieldList = Field(default_factory=list)
    mismatched_fields: FieldList = Field(default_factory=list)
    declared_loss_fields: FieldList = Field(default_factory=list)
    already_present: bool = Field(
        default=False,
        description="The item was already on the target (written by an earlier or interrupted "
        "run), so it was not written again; it was still read back and verified.",
    )


class Selection(_Model):
    """Which part of the exported data a migration moves (spec §8.2).

    Everything is still exported into the backup bundle; items outside the selection are left out
    of the import and the verification, and counted as ``left_out`` in the report.
    """

    since: AwareDatetime | None = Field(
        default=None,
        description="Keep items that end after this instant. Items without a zone (all-day, "
        "floating) are compared by wall-clock time in this value's UTC offset.",
    )
    until: AwareDatetime | None = Field(
        default=None,
        description="Keep items that start before this instant (exclusive). Items without a "
        "zone are compared by wall-clock time in this value's UTC offset.",
    )
    collections: Annotated[list[str], AfterValidator(_sorted_unique)] = Field(
        default_factory=list,
        description="Keep only these collections (calendars), by name, ignoring case. Empty "
        "means all.",
    )

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.since is not None and self.until is not None and self.since >= self.until:
            raise ValueError("since must be earlier than until")
        return self

    @property
    def empty(self) -> bool:
        return self.since is None and self.until is None and not self.collections

    def describe(self) -> str:
        """The selection in plain words, e.g. ``from 2025-01-01; calendars: Work``."""
        parts = []
        if self.since is not None:
            parts.append(f"from {_moment(self.since)}")
        if self.until is not None:
            parts.append(f"until {_moment(self.until)} (not included)")
        if self.collections:
            parts.append("calendars: " + ", ".join(self.collections))
        return "; ".join(parts) or "everything"


def _moment(value: Any) -> str:
    text: str = value.isoformat(timespec="minutes")
    return text[:10] if text[11:16] == "00:00" else text


class ReportSummary(_Model):
    total: int = Field(ge=0)
    verified: int = Field(ge=0)
    verified_with_declared_loss: int = Field(ge=0)
    mismatch: int = Field(ge=0)
    missing: int = Field(ge=0)
    already_present: int = Field(
        default=0, ge=0, description="Items found on the target and not written again."
    )
    left_out: int = Field(
        default=0,
        ge=0,
        description="Exported items outside the selection: kept in the backup, not migrated "
        "and not counted in `total`.",
    )

    @classmethod
    def from_results(cls, results: list[ItemResult], *, left_out: int = 0) -> Self:
        def count(status: ItemStatus) -> int:
            return sum(1 for r in results if r.status is status)

        return cls(
            total=len(results),
            verified=count(ItemStatus.VERIFIED),
            verified_with_declared_loss=count(ItemStatus.VERIFIED_WITH_DECLARED_LOSS),
            mismatch=count(ItemStatus.MISMATCH),
            missing=count(ItemStatus.MISSING),
            already_present=sum(1 for r in results if r.already_present),
            left_out=left_out,
        )


class VerificationReport(_Model):
    """The outcome of a migration: what arrived, what was lost, what failed."""

    report_version: Literal[1] = 1
    run_id: str = Field(min_length=1)
    started_at: AwareDatetime
    finished_at: AwareDatetime
    domain: Name
    dry_run: bool
    source: ConnectorInfo
    target: ConnectorInfo
    summary: ReportSummary
    items: list[ItemResult]
    losses: list[LossRecord]
    errors: list[str] = Field(
        default_factory=list,
        description="Problems that stopped part of the migration, e.g. a failed write.",
    )
    selection: Selection | None = Field(
        default=None, description="The part of the data that was migrated; absent means all."
    )
    warnings: list[DataWarning] = Field(
        default_factory=list,
        description="Odd things in the source data, such as an event that ends before it starts. "
        "Those items were migrated as they are; warnings do not affect `ok`.",
    )
    backup_encrypted: bool | None = Field(
        default=None,
        description="Whether the backup bundle of this run is encrypted with a passphrase "
        "(spec §7.1); absent in reports from versions that could not encrypt.",
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ok(self) -> bool:
        """True when nothing is mismatched or missing and no errors occurred."""
        return self.summary.mismatch == 0 and self.summary.missing == 0 and not self.errors

    @model_validator(mode="before")
    @classmethod
    def _ignore_serialised_ok(cls, data: Any) -> Any:
        # `ok` is computed and appears in serialised reports. It is always recomputed from the
        # contents, so a stale or edited value on input is ignored rather than trusted.
        if isinstance(data, dict) and "ok" in data:
            data = {k: v for k, v in data.items() if k != "ok"}
        return data

    @model_validator(mode="after")
    def _summary_matches_items(self) -> Self:
        if self.summary != ReportSummary.from_results(self.items, left_out=self.summary.left_out):
            raise ValueError("summary does not match items")
        if self.summary.left_out and self.selection is None:
            raise ValueError("items can only be left out by a selection")
        if self.finished_at < self.started_at:
            raise ValueError("finished_at is before started_at")
        return self


class UndoOutcome(StrEnum):
    REMOVED = "removed"
    ALREADY_GONE = "already_gone"
    KEPT = "kept"


class UndoItemResult(_Model):
    usmp_id: UsmpId
    type: Name
    target_native_id: str
    outcome: UndoOutcome
    reason: str | None = Field(
        default=None, description="Why the item was kept, e.g. it was changed after the migration."
    )


class UndoSummary(_Model):
    total: int = Field(ge=0, description="Items the migration created on the target.")
    removed: int = Field(ge=0)
    already_gone: int = Field(ge=0)
    kept: int = Field(ge=0)
    left_alone: int = Field(
        default=0,
        ge=0,
        description="Items that were already on the target before the migration: never touched "
        "and not counted in `total`.",
    )

    @classmethod
    def from_results(cls, results: list["UndoItemResult"], *, left_alone: int = 0) -> Self:
        def count(outcome: UndoOutcome) -> int:
            return sum(1 for r in results if r.outcome is outcome)

        return cls(
            total=len(results),
            removed=count(UndoOutcome.REMOVED),
            already_gone=count(UndoOutcome.ALREADY_GONE),
            kept=count(UndoOutcome.KEPT),
            left_alone=left_alone,
        )


class UndoReport(_Model):
    """The outcome of undoing a migration (spec §8.3): what was removed and what was kept."""

    report_version: Literal[1] = 1
    run_id: str = Field(min_length=1)
    started_at: AwareDatetime
    finished_at: AwareDatetime
    domain: Name
    target: ConnectorInfo
    migration_source: ConnectorInfo = Field(description="Where the undone migration read from.")
    bundle_items_sha256: Sha256 = Field(description="`items_sha256` of the migration's backup.")
    summary: UndoSummary
    items: list[UndoItemResult]
    errors: list[str] = Field(
        default_factory=list, description="Problems that stopped part of the undo."
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ok(self) -> bool:
        """True when no errors occurred. Kept items are not errors: they were left on purpose."""
        return not self.errors

    @model_validator(mode="before")
    @classmethod
    def _ignore_serialised_ok(cls, data: Any) -> Any:
        if isinstance(data, dict) and "ok" in data:
            data = {k: v for k, v in data.items() if k != "ok"}
        return data

    @model_validator(mode="after")
    def _summary_matches_items(self) -> Self:
        expected = UndoSummary.from_results(self.items, left_alone=self.summary.left_alone)
        if self.summary != expected:
            raise ValueError("summary does not match items")
        if self.finished_at < self.started_at:
            raise ValueError("finished_at is before started_at")
        return self


__all__ = [
    "ANY",
    "BundleManifest",
    "CapabilityManifest",
    "ConnectorInfo",
    "DomainCapability",
    "Item",
    "ItemResult",
    "ItemStatus",
    "LossReason",
    "LossRecord",
    "ReportSummary",
    "Selection",
    "Severity",
    "SourceRef",
    "ToolInfo",
    "TypeCapability",
    "TypeCount",
    "UndoItemResult",
    "UndoOutcome",
    "UndoReport",
    "UndoSummary",
    "VerificationReport",
]
