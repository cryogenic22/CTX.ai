"""Intermediate representation for the packer pipeline.

Mutable dataclasses bridging parsing → compression. These are converted
to frozen CTXDocument AST nodes by the compressor.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from ctxpack.core.layers import ContextLayer

# ── Value-level micro-syntax patterns ──

# Window/tolerance: ±3d, ±2w, ±1m, ±30m (minutes vs months disambiguated by context)
WINDOW_RE = re.compile(r"±(\d+)([dwm])\b")

# Conditional guards: only-if(...), when(...), if(...)
CONDITIONAL_RE = re.compile(r"\b(?:only-if|when|if)\(([^)]+)\)")


class Severity(Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class Certainty(Enum):
    EXPLICIT = "explicit"
    INFERRED = "inferred"
    UNCERTAIN = "uncertain"


@dataclass
class IRSource:
    """Provenance tracking for a parsed element.

    ``turn`` / ``timestamp`` carry conversational provenance for facts
    extracted from agent-session transcripts: ``turn`` is the message index
    within the session and renders as ``file#turn{n}`` so a fact can be
    traced to the exact exchange that produced it.
    """

    file: str
    line_start: int = 0
    line_end: int = 0
    version: str = ""
    turn: Optional[int] = None
    timestamp: str = ""

    def __str__(self) -> str:
        if self.turn is not None:
            return f"{self.file}#turn{self.turn}"
        if self.line_start and self.line_end:
            return f"{self.file}#L{self.line_start}-L{self.line_end}"
        if self.line_start:
            return f"{self.file}#L{self.line_start}"
        return self.file


@dataclass
class IRRelationship:
    """A typed relationship between two entities."""

    source_entity: str
    target_entity: str
    rel_type: str = "belongs-to"  # belongs-to, has-many, references
    via_field: str = ""
    cardinality: str = "1:1"  # 1:1, 1:N, M:N
    cascade: str = ""  # cascade-delete, cascade-archive, etc.
    required: bool = False
    source: Optional[IRSource] = None
    certainty: Certainty = Certainty.EXPLICIT


@dataclass
class IRField:
    """A single compressed rule or attribute within an entity.

    ``value`` stores already-compressed L2 notation.
    ``raw_value`` retains the original parsed structure for dedup/conflict detection.

    The ``layer`` / ``confidence`` / ``observation_count`` / ``expires_at``
    fields back the four-layer context architecture. They default to the
    RULES tier with full confidence so existing callers behave unchanged.
    """

    key: str
    value: str
    raw_value: Any = None
    source: Optional[IRSource] = None
    salience: float = 1.0
    certainty: Certainty = Certainty.EXPLICIT
    additional_sources: list[IRSource] = field(default_factory=list)
    layer: ContextLayer = ContextLayer.RULES
    confidence: float = 1.0
    observation_count: int = 0
    expires_at: Optional[float] = None
    # One line of a code block: repeats and order carry meaning, so it is
    # never merged with an equal line or moved by its content.
    is_code: bool = False


@dataclass
class IREntity:
    """A resolved domain entity (e.g. CUSTOMER, ORDER).

    ``layer`` and friends mirror IRField so an entity surfaced wholly from
    telemetry (INFERRED) or live state (AMBIENT) carries its own trust
    metadata even when its individual fields are unlabelled.
    """

    name: str
    aliases: list[str] = field(default_factory=list)
    fields: list[IRField] = field(default_factory=list)
    annotations: dict[str, str] = field(default_factory=dict)
    sources: list[IRSource] = field(default_factory=list)
    salience: float = 1.0
    relationships: list[IRRelationship] = field(default_factory=list)
    layer: ContextLayer = ContextLayer.RULES
    confidence: float = 1.0
    observation_count: int = 0
    expires_at: Optional[float] = None
    # Descriptions from other sources that the one in ``annotations`` replaced.
    replaced_descriptions: list[str] = field(default_factory=list)


@dataclass
class IRWarning:
    """A conflict or issue detected during packing.

    ``in_pack`` is False for one that is only reported to the caller, because
    writing it into the pack would change the bytes of existing packs.
    """

    entity: str
    message: str
    severity: Severity = Severity.WARNING
    source: Optional[IRSource] = None
    in_pack: bool = True


@dataclass
class IRCorpus:
    """Complete parsed corpus ready for compression."""

    domain: str = ""
    scope: str = ""
    author: str = ""
    entities: list[IREntity] = field(default_factory=list)
    standalone_rules: list[IRField] = field(default_factory=list)
    warnings: list[IRWarning] = field(default_factory=list)
    source_token_count: int = 0
    source_files: list[str] = field(default_factory=list)
