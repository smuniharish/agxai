"""Deterministic, provider-neutral attribution engines.

Scores are signed contributions to the selected decision: positive values
support it and negative values oppose it. Normalized results have an
absolute-score sum of one (or zero when every score is zero). Every engine is
deterministic: the same context always yields the same contributions in the
same order.
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Callable, Mapping, Sequence
from statistics import fmean
from types import MappingProxyType
from typing import TYPE_CHECKING, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..core.contracts import AttributionEngine
from ..core.models import (
    AttributionContribution,
    AttributionResult,
    DecisionFactor,
    Evidence,
    ExplanationContext,
)

if TYPE_CHECKING:
    from uuid import UUID


class AttributionRuleRequest(BaseModel):
    """What an `AttributionRule` receives: one factor and the context it is scored in."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    factor: DecisionFactor = Field(description="The decision factor to score.")
    context: ExplanationContext = Field(
        description="The explanation context of the decision the factor belongs to."
    )


type AttributionRule = Callable[[AttributionRuleRequest], float]
"""Score one factor: return a finite real number, signed like every contribution."""


def _normalize(
    contributions: Sequence[AttributionContribution],
) -> Sequence[AttributionContribution]:
    scale = max((abs(item.score) for item in contributions), default=0.0)
    if not scale:
        return contributions
    total = math.fsum(abs(item.score / scale) for item in contributions)
    return [
        item.model_copy(update={"score": (item.score / scale) / total}) for item in contributions
    ]


def _subject(context: ExplanationContext) -> UUID:
    return context.decision.id if context.decision else context.execution.id


class RuleBasedAttributionConfig(BaseModel):
    """Configuration of a `RuleBasedAttribution`, and its only constructor argument."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rules: Mapping[str, float | AttributionRule] = Field(
        default_factory=dict,
        description=(
            "Per-factor rules keyed by factor name: a finite constant score, or an "
            "`AttributionRule` called with one `AttributionRuleRequest`. Stored "
            "read-only."
        ),
    )
    normalize: bool = Field(
        default=True, description="Scale scores to an absolute-score sum of one."
    )

    @field_validator("rules", mode="after")
    @classmethod
    def _freeze_rules(
        cls, rules: Mapping[str, float | AttributionRule]
    ) -> Mapping[str, float | AttributionRule]:
        for name, rule in rules.items():
            if not callable(rule) and not math.isfinite(rule):
                raise ValueError(f"the constant rule for factor {name!r} must be finite")
        return MappingProxyType(dict(rules))


class RuleBasedAttribution(AttributionEngine):
    """Attribute a decision from its explicit `DecisionFactor`s.

    Each factor is scored, in order of precedence, by an `AttributionRule`
    called with one `AttributionRuleRequest`, a constant rule, the factor's own
    ``weight``, or ``1.0``. A rule must return a finite real number; anything
    else raises ``TypeError`` or ``ValueError`` naming the factor, and an
    exception the rule raises propagates unchanged. Rule-based scores carry no
    statistical confidence, so ``AttributionResult.confidence`` is ``None``.
    """

    def __init__(self, config: RuleBasedAttributionConfig | None = None) -> None:
        self.config = config or RuleBasedAttributionConfig()

    @property
    def rules(self) -> Mapping[str, float | AttributionRule]:
        """The configured per-factor rules (read-only)."""
        return self.config.rules

    @property
    def normalize(self) -> bool:
        """Whether results are normalized."""
        return self.config.normalize

    async def attribute(self, context: ExplanationContext) -> AttributionResult:
        """Score every factor of ``context.decision``, sorted by factor name."""
        factors = sorted(
            context.decision.factors if context.decision else [],
            key=lambda factor: factor.name,
        )
        contributions = [self._contribution(factor, context) for factor in factors]
        if self.normalize:
            contributions = _normalize(contributions)
        return AttributionResult(
            context=context.execution.context,
            subject_id=_subject(context),
            method="rule_based",
            contributions=contributions,
            normalized=self.normalize,
        )

    def _contribution(
        self, factor: DecisionFactor, context: ExplanationContext
    ) -> AttributionContribution:
        rule = self.rules.get(factor.name)
        if callable(rule):
            score = rule(AttributionRuleRequest(factor=factor, context=context))
            if isinstance(score, bool) or not isinstance(score, numbers.Real):
                raise TypeError(
                    f"attribution rule for factor {factor.name!r} returned "
                    f"{type(score).__name__}, not a real number"
                )
        elif rule is not None:
            score = rule
        elif factor.weight is not None:
            score = factor.weight
        else:
            score = 1.0
        score = float(score)
        if not math.isfinite(score):
            raise ValueError(f"attribution rule for factor {factor.name!r} returned {score}")
        return AttributionContribution(
            factor_id=factor.name,
            factor_type="decision_factor",
            score=score,
            label=factor.name,
            evidence_ids=sorted(factor.evidence_ids, key=str),
            rationale=f"Rule score for factor '{factor.name}'.",
        )


class EvidenceAttributionConfig(BaseModel):
    """Configuration of an `EvidenceAttribution`, and its only constructor argument."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    normalize: bool = Field(
        default=True, description="Scale scores to an absolute-score sum of one."
    )


class EvidenceAttribution(AttributionEngine):
    """Attribute a decision from the strength of its supporting evidence.

    Each evidence item scores ``confidence * quality`` (a missing value counts
    as ``1.0``). Only evidence referenced by the decision or its factors is
    considered; when the decision references none, all evidence in the context
    is. ``AttributionResult.confidence`` is the mean evidence strength, or
    ``None`` when no evidence was considered.
    """

    def __init__(self, config: EvidenceAttributionConfig | None = None) -> None:
        self.config = config or EvidenceAttributionConfig()

    @property
    def normalize(self) -> bool:
        """Whether results are normalized."""
        return self.config.normalize

    async def attribute(self, context: ExplanationContext) -> AttributionResult:
        """Score the evidence supporting ``context.decision``, sorted by evidence ID."""
        referenced: set[UUID] = set()
        if context.decision is not None:
            referenced.update(context.decision.evidence_ids)
            for factor in context.decision.factors:
                referenced.update(factor.evidence_ids)
        unique: dict[UUID, Evidence] = {}
        for item in context.evidence:
            previous = unique.get(item.id)
            if previous is not None and previous != item:
                raise ValueError("conflicting duplicate evidence IDs")
            unique[item.id] = item
        considered = sorted(
            (item for item in unique.values() if not referenced or item.id in referenced),
            key=lambda item: str(item.id),
        )
        contributions = [self._contribution(item) for item in considered]
        confidence = fmean(item.score for item in contributions) if contributions else None
        if self.normalize:
            contributions = _normalize(contributions)
        return AttributionResult(
            context=context.execution.context,
            subject_id=_subject(context),
            method="evidence",
            contributions=contributions,
            normalized=self.normalize,
            confidence=confidence,
            metadata={"evidence_count": len(considered)},
        )

    @staticmethod
    def _contribution(item: Evidence) -> AttributionContribution:
        confidence = 1.0 if item.confidence is None else item.confidence
        quality = 1.0 if item.quality is None else item.quality
        return AttributionContribution(
            factor_id=item.id,
            factor_type=str(item.evidence_type),
            score=confidence * quality,
            label=item.summary or item.content_reference,
            evidence_ids=[item.id],
            rationale="Evidence confidence multiplied by evidence quality.",
        )


class HybridAttributionConfig(BaseModel):
    """Configuration of a `HybridAttribution`, and its only constructor argument.

    Raises:
        pydantic.ValidationError: If a weight is negative or not finite, or
            both weights are zero.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    rule_based: RuleBasedAttribution | None = Field(
        default=None,
        description=(
            "Engine scoring decision factors; defaults to an unnormalized "
            "`RuleBasedAttribution`. Its own normalization is irrelevant: each "
            "family is normalized before weighting."
        ),
    )
    evidence: EvidenceAttribution | None = Field(
        default=None,
        description="Engine scoring evidence; defaults to an unnormalized `EvidenceAttribution`.",
    )
    rule_weight: float = Field(default=0.5, description="Share of the decision factors.")
    evidence_weight: float = Field(default=0.5, description="Share of the evidence.")
    normalize: bool = Field(
        default=True, description="Scale the combined scores to an absolute-score sum of one."
    )

    @model_validator(mode="after")
    def _valid_weights(self) -> Self:
        weights = (self.rule_weight, self.evidence_weight)
        if not all(math.isfinite(weight) and weight >= 0 for weight in weights) or not any(weights):
            raise ValueError("attribution weights must be finite, non-negative, and not both zero")
        return self


class HybridAttribution(AttributionEngine):
    """Combine decision factors and evidence, each with a fixed share (the default engine).

    Each family's scores are first normalized to an absolute sum of one, then
    multiplied by ``rule_weight`` (decision factors) or ``evidence_weight``
    (evidence), merged, sorted by ``(factor_id, factor_type)``, and normalized
    again. When both families are present, the weights are therefore the shares
    of attribution they receive, however many factors or evidence items each
    has; when one is empty, the other receives everything.
    ``AttributionResult.confidence`` is the evidence engine's mean evidence
    strength.
    """

    def __init__(self, config: HybridAttributionConfig | None = None) -> None:
        self.config = config or HybridAttributionConfig()
        self.rule_based = self.config.rule_based or RuleBasedAttribution(
            RuleBasedAttributionConfig(normalize=False)
        )
        self.evidence = self.config.evidence or EvidenceAttribution(
            EvidenceAttributionConfig(normalize=False)
        )

    @property
    def rule_weight(self) -> float:
        """The share of the decision factors."""
        return self.config.rule_weight

    @property
    def evidence_weight(self) -> float:
        """The share of the evidence."""
        return self.config.evidence_weight

    @property
    def normalize(self) -> bool:
        """Whether the combined result is normalized."""
        return self.config.normalize

    async def attribute(self, context: ExplanationContext) -> AttributionResult:
        """Return the weighted combination of rule and evidence contributions."""
        rules = await self.rule_based.attribute(context)
        evidence = await self.evidence.attribute(context)
        contributions = [
            item.model_copy(update={"score": item.score * self.rule_weight})
            for item in _normalize(rules.contributions)
        ] + [
            item.model_copy(update={"score": item.score * self.evidence_weight})
            for item in _normalize(evidence.contributions)
        ]
        contributions.sort(key=lambda item: (str(item.factor_id), item.factor_type))
        if self.normalize:
            contributions = _normalize(contributions)
        return AttributionResult(
            context=context.execution.context,
            subject_id=_subject(context),
            method="hybrid",
            contributions=contributions,
            normalized=self.normalize,
            confidence=evidence.confidence,
            metadata={
                "rule_weight": self.rule_weight,
                "evidence_weight": self.evidence_weight,
            },
        )
