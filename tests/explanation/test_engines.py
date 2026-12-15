import asyncio
import base64
import json
import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from agxai import (
    Decision,
    DecisionFactor,
    DecisionFactorInput,
    Evidence,
    Explanation,
    ExplanationContext,
    LLMExplanationEngine,
    LLMExplanationEngineConfig,
    MemoryOperation,
    PolicyAction,
    PolicyDecision,
    SourceReference,
    StartRunRequest,
    StructuredExplanationEngine,
    XAIConfig,
    XAIInstrumentationError,
    XAIRuntime,
)
from agxai.core import (
    AttributionContribution,
    AttributionResult,
    ExecutionStatus,
    ExplanationEngine,
    MemoryReference,
)
from agxai.core.inputs import DecisionInput, ExplanationRequest
from agxai.explanation import ExplanationDraft
from agxai.explanation.engines import (
    _block_text,
    _Disclosure,
    _enforce_custom_output,
    _filtered_engine_context,
)
from tests.fakes import scripted_model
from tests.helpers import context, evolve, execution, explanation_context

SECTIONS = ("reasons", "contributing_factors", "supporting_evidence")
APPROVED_SUMMARY = "The routing decision selected 'HUMAN_REVIEW'."
APPROVED_REASON = "Selected action: HUMAN_REVIEW."
APPROVED_JSON = json.dumps({"summary": APPROVED_SUMMARY, "reasons": [APPROVED_REASON]})


def deny(
    *fields: str,
    allowed: bool = True,
    reason: str | None = None,
    allow_only: set[str] | None = None,
) -> PolicyDecision:
    return PolicyDecision(
        context=context(),
        policy_id="test",
        action=PolicyAction.EXPOSE,
        allowed=allowed,
        denied_fields=set(fields),
        allowed_fields=allow_only or set(),
        withhold_related=False,
        reason=reason,
    )


def with_attribution(context_: ExplanationContext) -> ExplanationContext:
    attribution = AttributionResult(
        context=context_.execution.context,
        subject_id=context_.execution.id,
        method="test",
        contributions=[
            AttributionContribution(factor_id="small", factor_type="t", score=0.1),
            AttributionContribution(factor_id="negative", factor_type="t", score=-0.6),
            AttributionContribution(factor_id="large", factor_type="t", score=0.3),
        ],
    )
    return context_.model_copy(update={"attribution": attribution})


def with_shared_context(context_: ExplanationContext, **changes: object) -> ExplanationContext:
    """Apply ``changes`` to the execution context shared by every record in ``context_``."""
    ctx = evolve(context_.execution.context, **changes)

    def move(record: Any) -> Any:
        return None if record is None else record.model_copy(update={"context": ctx})

    return context_.model_copy(
        update={
            "execution": move(context_.execution),
            "decision": move(context_.decision),
            "attribution": move(context_.attribution),
            "evidence": tuple(move(item) for item in context_.evidence),
            "policies": tuple(move(policy) for policy in context_.policies),
        }
    )


async def test_structured_explanation_renders_decision_facts() -> None:
    result = await StructuredExplanationEngine().explain(with_attribution(explanation_context()))

    assert result.summary == "The routing decision selected 'HUMAN_REVIEW'."
    assert result.reasons == (
        "Selected action: HUMAN_REVIEW.",
        "Alternatives considered: AUTO_APPROVE.",
        "Factor risk was 0.91.",
        "Factor threshold was 0.8.",
        "Decision confidence: 0.9.",
    )
    assert [item.factor_id for item in result.contributing_factors] == [
        "negative",
        "large",
        "small",
    ]
    assert len(result.supporting_evidence) == 2
    assert result.disclosure == ()
    assert result.metadata == {"engine": "structured"}


async def test_summary_for_custom_decisions_and_missing_decisions() -> None:
    ctx = context()
    custom = Decision(context=ctx, decision_type="custom", selected_action="ship")
    failed = execution(ctx).model_copy(update={"status": ExecutionStatus.FAILED})

    with_custom = await StructuredExplanationEngine().explain(
        ExplanationContext(execution=execution(ctx), decision=custom)
    )
    without = await StructuredExplanationEngine().explain(ExplanationContext(execution=failed))

    assert with_custom.summary == "The decision selected 'ship'."
    assert without.summary == "No decision was recorded for this execution (status: failed)."
    assert without.reasons == ("No decision was recorded.",)


@pytest.mark.parametrize("field", SECTIONS)
async def test_each_section_can_be_withheld(field: str) -> None:
    result = await StructuredExplanationEngine().explain(
        with_attribution(explanation_context(policies=[deny(field, reason="Customer view.")]))
    )

    assert getattr(result, field) == ()
    assert result.disclosure[-1] == "Customer view."
    assert any("withheld by policy" in note for note in result.disclosure)
    for other in set(SECTIONS) - {field}:
        assert getattr(result, other)


async def test_denied_exposure_withholds_every_section_without_false_claims() -> None:
    result = await StructuredExplanationEngine().explain(
        with_attribution(explanation_context(policies=[deny(allowed=False), deny("reasons")]))
    )

    assert result.reasons == result.contributing_factors == result.supporting_evidence == ()
    assert "No decision" not in " ".join(result.reasons + result.disclosure)
    assert result.disclosure == ()
    assert "HUMAN_REVIEW" not in result.summary


async def test_withholding_contributing_factors_also_removes_factor_values_from_reasons() -> None:
    result = await StructuredExplanationEngine().explain(
        explanation_context(policies=[deny("contributing_factors")])
    )

    assert result.reasons == (
        "Selected action: HUMAN_REVIEW.",
        "Alternatives considered: AUTO_APPROVE.",
        "Decision confidence: 0.9.",
    )


async def test_allowed_fields_act_as_an_allowlist() -> None:
    result = await StructuredExplanationEngine().explain(
        with_attribution(
            explanation_context(
                policies=[
                    deny(
                        allow_only={
                            "reasons",
                            "selected_action",
                            "candidate_actions",
                            "confidence",
                            "disclosure",
                        }
                    )
                ]
            )
        )
    )

    assert result.reasons == (
        "Selected action: HUMAN_REVIEW.",
        "Alternatives considered: AUTO_APPROVE.",
        "Decision confidence: 0.9.",
    )
    assert result.contributing_factors == result.supporting_evidence == ()
    assert result.disclosure == (
        "Contributing factors are withheld by policy.",
        "Supporting evidence is withheld by policy.",
        "Additional explanation details are withheld by policy.",
    )


async def test_non_exposure_policies_are_ignored() -> None:
    capture = PolicyDecision(
        context=context(),
        policy_id="p",
        action=PolicyAction.CAPTURE,
        allowed=False,
        reason="capture only",
    )

    result = await StructuredExplanationEngine().explain(explanation_context(policies=[capture]))

    assert result.reasons
    assert result.disclosure == ()


async def test_explanation_rejects_a_policy_from_another_run() -> None:
    context_ = explanation_context()
    foreign_policy = deny("selected_action")
    context_ = context_.model_copy(update={"policies": [foreign_policy]})

    with pytest.raises(ValueError, match="same execution context"):
        await StructuredExplanationEngine().explain(context_)


@given(
    denied=st.sets(st.sampled_from(SECTIONS)),
    allow_only=st.sets(st.sampled_from(SECTIONS)),
    allowed=st.booleans(),
)
async def test_disclosure_always_explains_every_withheld_section(
    denied, allow_only, allowed
) -> None:
    result = await StructuredExplanationEngine().explain(
        with_attribution(
            explanation_context(policies=[deny(*denied, allowed=allowed, allow_only=allow_only)])
        )
    )

    not_allowlisted = set(SECTIONS) - allow_only if allow_only else set()
    withheld = set(SECTIONS) if not allowed else denied | not_allowlisted
    for field in SECTIONS:
        if field in withheld:
            assert getattr(result, field) == ()
        elif not allow_only:
            assert getattr(result, field)
    if not allowed or allow_only:
        assert result.disclosure == ()
    else:
        assert len(result.disclosure) == len(withheld) == len(set(result.disclosure))
    if "contributing_factors" in withheld:
        assert not any(reason.startswith("Factor ") for reason in result.reasons)


def model_returning(payload: object) -> RunnableLambda:
    return RunnableLambda(lambda _: payload)


async def test_llm_engine_requires_explicit_enablement_and_a_model() -> None:
    calls: list[object] = []

    async def record(value: object) -> str:
        calls.append(value)
        return "{}"

    disabled = LLMExplanationEngine(LLMExplanationEngineConfig(model=RunnableLambda(record)))
    assert disabled.enabled is False
    with pytest.raises(RuntimeError, match="disabled"):
        await disabled.explain(explanation_context())
    assert calls == []
    assert LLMExplanationEngine().model is None


@pytest.mark.parametrize(
    ("kwargs", "error", "message"),
    [
        ({"enabled": True}, ValueError, "requires a model"),
        ({"timeout": 0}, ValueError, "timeout"),
        ({"timeout": -1.0}, ValueError, "timeout"),
        ({"timeout": float("nan")}, ValueError, "timeout"),
        ({"timeout": float("inf")}, ValueError, "timeout"),
        ({"timeout": True}, ValueError, "timeout"),
        ({"timeout": "5"}, ValueError, "timeout"),
        ({"enabled": 1}, TypeError, "enabled"),
        ({"model": object()}, ValueError, "ainvoke"),
    ],
)
def test_llm_engine_config_rejects_invalid_values(
    kwargs: dict[str, object], error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        LLMExplanationEngineConfig(**kwargs)  # type: ignore[arg-type]


def test_llm_engine_config_is_immutable_and_exposed() -> None:
    model = model_returning("{}")
    config = LLMExplanationEngineConfig(model=model, enabled=True, timeout=2)
    engine = LLMExplanationEngine(config)
    assert (engine.config, engine.model, engine.enabled, engine.timeout) == (config, model, True, 2)
    with pytest.raises(AttributeError):
        config.timeout = 1  # type: ignore[misc]


@pytest.mark.parametrize(
    "response",
    [
        APPROVED_JSON,
        f"```json\n{APPROVED_JSON}\n```",
        AIMessage(content=APPROVED_JSON),
        AIMessage(
            content=[
                {"type": "text", "text": APPROVED_JSON[:20]},
                APPROVED_JSON[20:],
            ]
        ),
        ExplanationDraft(summary=APPROVED_SUMMARY, reasons=[APPROVED_REASON]),
    ],
    ids=["json", "fenced", "message", "content-blocks", "draft"],
)
async def test_llm_engine_accepts_supported_response_shapes(response: object) -> None:
    engine = LLMExplanationEngine(
        LLMExplanationEngineConfig(model=model_returning(response), enabled=True)
    )

    result = await engine.explain(explanation_context())

    assert result.summary == APPROVED_SUMMARY
    assert result.reasons == (APPROVED_REASON,)
    assert result.metadata == {"engine": "llm", "validated": True}


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ("not json", "valid JSON"),
        (json.dumps({"summary": "x", "hidden_reasoning": "no"}), "schema validation"),
        (json.dumps({"reasons": ["missing summary"]}), "schema validation"),
        (json.dumps(["not", "an", "object"]), "schema validation"),
        (json.dumps({"summary": "x", "reasons": "not a list"}), "schema validation"),
        (json.dumps({"summary": "x" * 17000}), "size limit"),
    ],
)
async def test_llm_engine_rejects_invalid_output(response: str, message: str) -> None:
    engine = LLMExplanationEngine(
        LLMExplanationEngineConfig(model=model_returning(response), enabled=True)
    )

    with pytest.raises(ValueError, match=message):
        await engine.explain(explanation_context())


def test_llm_validation_accepts_text_blocks_and_rejects_non_text_blocks() -> None:
    content = json.dumps({"summary": APPROVED_SUMMARY, "reasons": [], "disclosure": []})

    draft = LLMExplanationEngine._validate(AIMessage(content=[{"type": "text", "text": content}]))

    assert draft.summary == APPROVED_SUMMARY
    with pytest.raises(ValueError, match="non-text content block"):
        LLMExplanationEngine._validate(AIMessage(content=[{"type": "image"}]))
    with pytest.raises(ValueError, match="non-text content block"):
        _block_text(object())


@pytest.mark.parametrize(
    "fence",
    ["```JSON\n{}\n```", "  ```\n{}\n```  ", "```json{}```"],
    ids=["uppercase-tag", "untagged-padded", "single-line"],
)
def test_llm_validation_unwraps_code_fence_variants(fence: str) -> None:
    content = json.dumps({"summary": APPROVED_SUMMARY, "reasons": []})

    draft = LLMExplanationEngine._validate(fence.replace("{}", content))

    assert draft.summary == APPROVED_SUMMARY


def test_llm_validation_rejects_an_unclosed_fence_in_linear_time() -> None:
    # A backtracking fence regex took cubic time on this shape (CWE-1333).
    hostile = "```json" + " " * 16000

    started = time.perf_counter()
    with pytest.raises(ValueError, match="valid JSON"):
        LLMExplanationEngine._validate(hostile)

    assert time.perf_counter() - started < 1


def test_disclosure_checks_many_short_tokens_with_one_cached_pattern() -> None:
    disclosure = _Disclosure(explanation_context())
    disclosure.hidden_tokens.update(f"t{index}" for index in range(3000))

    pattern = disclosure._tokens()
    started = time.perf_counter()
    for index in range(2000):
        assert disclosure.safe(f"ordinary text {index}")

    assert disclosure._tokens() is pattern
    assert time.perf_counter() - started < 5
    assert not disclosure.safe("value t2999 here")
    assert disclosure.safe("value t29990 here")
    disclosure.hidden_tokens.add("zz")
    assert disclosure._tokens() is not pattern
    assert not disclosure.safe("a zz b")


def test_default_denials_are_applied_even_without_a_policy() -> None:
    disclosure = _Disclosure(ExplanationContext(execution=execution()))

    assert disclosure.denies("raw_content")
    assert disclosure.denies("private_memory")
    assert disclosure.denies("content_reference")


async def test_llm_never_accepts_generated_disclosure_or_withheld_reasons() -> None:
    context_ = explanation_context(policies=[deny("reasons", reason="Policy.")])
    payload = {"summary": APPROVED_SUMMARY, "reasons": ["Risk 0.91"], "disclosure": ["Model note."]}
    engine = LLMExplanationEngine(
        LLMExplanationEngineConfig(model=model_returning(payload), enabled=True)
    )
    with pytest.raises(ValueError, match="authorized"):
        await engine.explain(context_)
    safe = LLMExplanationEngine(
        LLMExplanationEngineConfig(
            model=model_returning({"summary": APPROVED_SUMMARY, "reasons": [], "disclosure": []}),
            enabled=True,
        )
    )

    result = await safe.explain(context_)
    assert result.reasons == ()
    assert result.disclosure == (
        "Decision reasons are withheld by policy.",
        "Policy.",
    )


async def test_llm_prompt_contains_only_permitted_facts() -> None:
    prompts: list[str] = []

    def capture(prompt: str) -> str:
        prompts.append(prompt)
        payload = json.loads(prompt)
        return json.dumps(
            {"summary": payload["approved_summary"], "reasons": payload["approved_reasons"]}
        )

    engine = LLMExplanationEngine(
        LLMExplanationEngineConfig(model=RunnableLambda(capture), enabled=True)
    )
    context_ = evolve(explanation_context(), evidence__0__summary="EVIDENCE_NOT_NEEDED_BY_MODEL")
    result = await engine.explain(context_)
    await engine.explain(explanation_context(policies=[deny("reasons", "supporting_evidence")]))
    await engine.explain(explanation_context(policies=[deny("contributing_factors")]))
    await engine.explain(ExplanationContext(execution=execution()))

    full, restricted, no_factors, empty = (json.loads(prompt) for prompt in prompts)
    for payload in (full, restricted, no_factors, empty):
        assert set(payload) == {
            "approved_summary",
            "approved_reasons",
            "output_schema",
            "instructions",
        }
    assert full["approved_summary"] == APPROVED_SUMMARY
    assert APPROVED_REASON in full["approved_reasons"]
    assert restricted["approved_reasons"] == []
    assert all("Factor" not in reason for reason in no_factors["approved_reasons"])
    assert empty["approved_reasons"] == ["No decision was recorded."]
    assert len(result.supporting_evidence) == 2
    assert "EVIDENCE_NOT_NEEDED_BY_MODEL" not in prompts[0]
    assert "hidden reasoning" in full["instructions"]
    assert "untrusted data" in full["instructions"]


async def test_llm_engine_times_out() -> None:
    async def slow(_: str) -> str:
        await asyncio.sleep(1)
        return "{}"

    engine = LLMExplanationEngine(
        LLMExplanationEngineConfig(model=RunnableLambda(slow), enabled=True, timeout=0.01)
    )

    with pytest.raises(TimeoutError):
        await engine.explain(explanation_context())


async def test_llm_engine_explains_a_recorded_decision_through_a_chat_model() -> None:
    # The offline twin of tests/live/test_llm_explanation_live.py: a LangChain chat
    # model, not a plain runnable, answering through the runtime.
    model = scripted_model(
        AIMessage(
            content=json.dumps(
                {
                    "summary": APPROVED_SUMMARY,
                    "reasons": ["Factor fraud_risk_score was 0.91."],
                }
            )
        )
    )
    runtime = XAIRuntime(config=XAIConfig(llm_explanation_enabled=True))
    runtime.register(LLMExplanationEngine(LLMExplanationEngineConfig(model=model, enabled=True)))
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        decision = await runtime.record_decision(
            DecisionInput(
                selected_action="HUMAN_REVIEW",
                decision_type="routing",
                factors=[DecisionFactorInput(name="fraud_risk_score", value=0.91)],
            )
        )

    explanation = await runtime.explain_decision(
        ExplanationRequest(decision_id=decision.id, audience="end_user")
    )

    assert explanation.metadata == {"engine": "llm", "validated": True}
    assert explanation.summary == APPROVED_SUMMARY
    assert explanation.reasons == ("Factor fraud_risk_score was 0.91.",)


@pytest.mark.parametrize("audience", ["end_user", "developer", "operator", "administrative"])
async def test_denied_selected_action_cannot_leak_through_other_fields(audience: str) -> None:
    secret = "RESTRICTED_ACTION_73819"
    original = explanation_context(
        audience=audience, policies=[deny("selected_action", reason=f"Action: {secret}")]
    )
    assert original.decision is not None
    decision = original.decision.model_copy(
        update={
            "selected_action": secret,
            "candidate_actions": ["OTHER", secret],
            "factors": [DecisionFactor(name="route", value=secret)],
        }
    )
    attribution = AttributionResult(
        context=original.execution.context,
        subject_id=decision.id,
        method="test",
        contributions=[
            AttributionContribution(
                factor_id="route",
                factor_type="decision_factor",
                score=1,
                label=secret,
                rationale=f"Selected {secret}",
                metadata={"selected": secret},
            )
        ],
    )
    execution_ = original.execution.model_copy(
        update={
            "context": original.execution.context.model_copy(update={"metadata": {"route": secret}})
        }
    )
    context_ = original.model_copy(
        update={"execution": execution_, "decision": decision, "attribution": attribution}
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert secret not in result.model_dump_json()
    assert "OTHER" in " ".join(result.reasons)


@pytest.mark.parametrize(
    ("field", "forbidden"),
    [
        ("decision_type", "routing"),
        ("candidate_actions", "AUTO_APPROVE"),
        ("confidence", "0.9"),
    ],
)
async def test_denied_decision_fields_are_not_disclosed_indirectly(
    field: str, forbidden: str
) -> None:
    context_ = explanation_context(policies=[deny(field)])
    if field == "confidence":
        assert context_.decision is not None
        context_ = evolve(context_, decision__confidence=0.87654321)
        forbidden = "0.87654321"
    result = await StructuredExplanationEngine().explain(context_)

    assert forbidden.casefold() not in result.model_dump_json().casefold()


@pytest.mark.parametrize("kind", ["structured", "llm"])
@pytest.mark.parametrize(
    "encoded",
    [
        "%48%55%4D%41%4E%5F%52%45%56%49%45%57",
        "%2548%2555%254D%2541%254E%255F%2552%2545%2556%2549%2545%2557",
        "&#72;&#85;&#77;&#65;&#78;&#95;&#82;&#69;&#86;&#73;&#69;&#87;",
        r"\u0048\u0055\u004d\u0041\u004e\u005f\u0052\u0045\u0056\u0049\u0045\u0057",
        r"\x48\x55\x4d\x41\x4e\x5f\x52\x45\x56\x49\x45\x57",
        base64.b64encode(b"Chosen action was HUMAN_REVIEW").decode(),
        base64.urlsafe_b64encode("\u2fff HUMAN_REVIEW".encode()).decode().rstrip("="),
        base64.b64encode(base64.b64encode(base64.b64encode(b"HUMAN_REVIEW"))).decode(),
        b"Chosen action was HUMAN_REVIEW".hex(),
        "H U M A N _ R E V I E W",
        "HUMAN\u200b_REVIEW",
        "\uff28\uff35\uff2d\uff21\uff2e_\uff32\uff25\uff36\uff29\uff25\uff37",
    ],
)
async def test_encoded_denied_action_is_removed_from_partial_explanations(
    kind: str, encoded: str
) -> None:
    context_ = with_attribution(
        explanation_context(policies=[deny("selected_action", reason=encoded)])
    )
    assert context_.decision is not None
    assert context_.attribution is not None
    context_ = evolve(
        context_,
        decision__decision_type=encoded,
        attribution__contributions__0__label=encoded,
        attribution__contributions__0__rationale=encoded,
        decision__factors=(DecisionFactor(name="note", value=encoded),),
        evidence__0__summary=encoded,
    )
    context_ = with_shared_context(context_, metadata__note=encoded)
    prompts: list[str] = []

    def respond(prompt: str) -> str:
        prompts.append(prompt)
        payload = json.loads(prompt)
        return json.dumps(
            {"summary": payload["approved_summary"], "reasons": payload["approved_reasons"]}
        )

    engine = (
        StructuredExplanationEngine()
        if kind == "structured"
        else LLMExplanationEngine(
            LLMExplanationEngineConfig(model=RunnableLambda(respond), enabled=True)
        )
    )
    result = await engine.explain(context_)

    assert result.context.metadata["note"] == "[withheld]"
    assert all(
        encoded not in text for text in [result.summary, *result.reasons, *result.disclosure]
    )
    assert all(
        item.label != encoded and item.rationale != encoded for item in result.contributing_factors
    )
    assert all(
        encoded not in json.dumps(json.loads(prompt), ensure_ascii=False) for prompt in prompts
    )
    assert any("AUTO_APPROVE" in reason for reason in result.reasons)


@pytest.mark.parametrize(
    "text",
    [r"\Uffffffff", "////////", "deadbee", "43686f73ff", "a" * 7, "VISIBLE_OTHER_ACTION"],
)
async def test_invalid_encoding_and_short_unrelated_text_are_preserved(text: str) -> None:
    context_ = with_shared_context(
        explanation_context(policies=[deny("selected_action")]), metadata__note=text
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert result.context.metadata["note"] == text


@pytest.mark.parametrize("restricted", [False, True])
async def test_excessive_disclosure_text_fails_before_calling_model(restricted: bool) -> None:
    context_ = explanation_context(policies=[deny("selected_action")])
    assert context_.decision is not None
    if restricted:
        context_ = evolve(context_, decision__selected_action="x" * 65537)
    else:
        context_ = with_shared_context(context_, metadata__note="x" * 65537)
    calls = []

    def respond(prompt: str) -> str:
        calls.append(prompt)
        return APPROVED_JSON

    with pytest.raises(ValueError, match="text size limit"):
        await LLMExplanationEngine(
            LLMExplanationEngineConfig(model=RunnableLambda(respond), enabled=True)
        ).explain(context_)
    assert calls == []


@pytest.mark.parametrize(
    ("field", "secret"),
    [
        ("context", "RESTRICTED_TENANT_973"),
        ("execution_status", "completed"),
        ("attribution", "RESTRICTED_ATTRIBUTION_384"),
        ("supporting_evidence", "RESTRICTED_EVIDENCE_TYPE_145"),
        ("disclosure", "RESTRICTED_POLICY_REASON_936"),
    ],
)
async def test_denied_input_details_do_not_reappear_in_output_or_model_prompt(
    field: str, secret: str
) -> None:
    policy = deny(field, reason=secret if field == "disclosure" else None)
    context_ = explanation_context(policies=[policy])
    assert context_.decision is not None
    context_ = evolve(context_, decision__selected_action=f"action-{secret}")
    assert context_.decision is not None
    if field == "context":
        context_ = with_shared_context(context_, tenant_id=secret)
    elif field == "attribution":
        attribution = AttributionResult(
            context=context_.execution.context,
            subject_id=context_.decision.id,
            method="test",
            contributions=[
                AttributionContribution(
                    factor_id="factor", factor_type="test", score=1, label=secret
                )
            ],
        )
        context_ = evolve(context_, attribution=attribution)
    elif field == "supporting_evidence":
        context_ = evolve(context_, evidence__0__evidence_type=secret)
    prompts: list[str] = []

    def respond(prompt: str) -> str:
        prompts.append(prompt)
        payload = json.loads(prompt)
        return json.dumps({"summary": payload["approved_summary"], "reasons": []})

    result = await LLMExplanationEngine(
        LLMExplanationEngineConfig(model=RunnableLambda(respond), enabled=True)
    ).explain(context_)

    assert secret not in result.model_dump_json()
    assert secret not in prompts[0]


@pytest.mark.parametrize("kind", ["structured", "llm"])
async def test_engine_metadata_does_not_repeat_a_denied_action(kind: str) -> None:
    context_ = explanation_context(policies=[deny("selected_action")])
    assert context_.decision is not None
    context_ = evolve(context_, decision__selected_action=kind)

    def respond(prompt: str) -> str:
        payload = json.loads(prompt)
        return json.dumps({"summary": payload["approved_summary"], "reasons": []})

    engine = (
        StructuredExplanationEngine()
        if kind == "structured"
        else LLMExplanationEngine(
            LLMExplanationEngineConfig(model=RunnableLambda(respond), enabled=True)
        )
    )
    result = await engine.explain(context_)

    assert kind not in json.dumps(result.model_dump(mode="json")["metadata"])


async def test_denied_evidence_reference_from_attribution_cannot_leak_indirectly() -> None:
    context_ = explanation_context(policies=[deny("supporting_evidence")])
    assert context_.decision is not None
    hidden_id = uuid4()
    attribution = AttributionResult(
        context=context_.execution.context,
        subject_id=context_.decision.id,
        method="test",
        contributions=[
            AttributionContribution(
                factor_id="factor",
                factor_type="decision_factor",
                score=0.5,
                evidence_ids=[hidden_id],
            )
        ],
    )
    context_ = evolve(
        context_, decision__selected_action=f"action-{hidden_id}", attribution=attribution
    )
    prompts: list[str] = []

    def respond(prompt: str) -> str:
        prompts.append(prompt)
        payload = json.loads(prompt)
        return json.dumps({"summary": payload["approved_summary"], "reasons": []})

    result = await LLMExplanationEngine(
        LLMExplanationEngineConfig(model=RunnableLambda(respond), enabled=True)
    ).explain(context_)

    assert str(hidden_id) not in result.model_dump_json()
    assert str(hidden_id) not in prompts[0]


@pytest.mark.parametrize("source", ["private_memory", "evidence_description", "evidence_source"])
async def test_restricted_nested_details_are_removed_from_other_explanation_text(
    source: str,
) -> None:
    secret = "RESTRICTED_NESTED_VALUE_472"
    fields = {
        "private_memory": (),
        "evidence_description": ("evidence_descriptions",),
        "evidence_source": ("supporting_evidence",),
    }
    context_ = explanation_context(policies=[deny(*fields[source])])
    assert context_.decision is not None
    context_ = evolve(context_, decision__selected_action=f"action-{secret}")
    assert context_.decision is not None
    if source == "private_memory":
        memory = MemoryReference(
            context=context_.execution.context,
            memory_id=secret,
            operation=MemoryOperation.READ,
            private=True,
        )
        context_ = evolve(context_, execution__memory=(*context_.execution.memory, memory))
    elif source == "evidence_description":
        attribution = AttributionResult(
            context=context_.execution.context,
            subject_id=context_.decision.id,
            method="test",
            contributions=[
                AttributionContribution(
                    factor_id="factor", factor_type="decision_factor", score=0.5, label=secret
                )
            ],
        )
        context_ = evolve(context_, attribution=attribution)
    else:
        source_reference = SourceReference(source_id=secret, source_type="document")
        context_ = evolve(context_, evidence__0__source=source_reference)
    prompts: list[str] = []

    def respond(prompt: str) -> str:
        prompts.append(prompt)
        payload = json.loads(prompt)
        return json.dumps({"summary": payload["approved_summary"], "reasons": []})

    result = await LLMExplanationEngine(
        LLMExplanationEngineConfig(model=RunnableLambda(respond), enabled=True)
    ).explain(context_)

    assert secret not in result.model_dump_json()
    assert secret not in prompts[0]


async def test_short_denied_context_identifier_does_not_hide_unrelated_word() -> None:
    context_ = explanation_context(policies=[deny("context")])
    assert context_.decision is not None
    context_ = evolve(context_, decision__selected_action="APPROVE")

    result = await StructuredExplanationEngine().explain(context_)

    assert "APPROVE" in result.summary


async def test_summary_and_metadata_can_be_withheld_independently() -> None:
    context_ = with_attribution(explanation_context(policies=[deny("summary", "metadata")]))
    assert context_.attribution is not None
    context_ = evolve(
        context_, attribution__contributions__0__metadata__private_note="metadata-secret"
    )
    context_ = with_shared_context(context_, metadata__private_note="metadata-secret")

    result = await StructuredExplanationEngine().explain(context_)

    assert "HUMAN_REVIEW" not in result.summary
    assert result.metadata == {}
    assert result.context.metadata == {}
    assert all(not factor.metadata for factor in result.contributing_factors)


async def test_required_audience_identity_and_timestamp_fields_can_be_withheld() -> None:
    secret_audience = "RESTRICTED_AUDIENCE_843"
    context_ = explanation_context(
        audience=secret_audience, policies=[deny("audience", "id", "timestamp")]
    )
    prompts: list[str] = []

    def respond(prompt: str) -> str:
        prompts.append(prompt)
        payload = json.loads(prompt)
        return json.dumps({"summary": payload["approved_summary"], "reasons": []})

    result = await LLMExplanationEngine(
        LLMExplanationEngineConfig(model=RunnableLambda(respond), enabled=True)
    ).explain(context_)

    assert secret_audience not in result.model_dump_json()
    assert secret_audience not in prompts[0]
    assert result.id == UUID(int=0)
    assert result.timestamp == datetime(1970, 1, 1, tzinfo=UTC)


async def test_explicit_deny_overrides_an_allow_rule_for_the_same_field() -> None:
    context_ = explanation_context(
        policies=[deny(allow_only={"summary", "selected_action"}), deny("selected_action")]
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert "HUMAN_REVIEW" not in result.model_dump_json()


async def test_llm_never_receives_or_returns_denied_action_from_untrusted_output() -> None:
    secret = "RESTRICTED_ACTION_73819"
    context_ = explanation_context(policies=[deny("selected_action")])
    assert context_.decision is not None
    context_ = evolve(
        context_, decision__selected_action=secret, decision__candidate_actions=("OTHER", secret)
    )
    prompts: list[str] = []

    def malicious(prompt: str) -> str:
        prompts.append(prompt)
        return json.dumps(
            {"summary": secret, "reasons": [secret], "disclosure": [f"reveal {secret}"]}
        )

    engine = LLMExplanationEngine(
        LLMExplanationEngineConfig(model=RunnableLambda(malicious), enabled=True)
    )
    with pytest.raises(ValueError, match="authorized"):
        await engine.explain(context_)

    assert len(prompts) == 1
    assert secret not in prompts[0]


untrusted_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=12),
    lambda children: (
        st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=12), children, max_size=3)
    ),
    max_leaves=10,
)
draft_like = st.fixed_dictionaries(
    {},
    optional={
        "summary": untrusted_json,
        "reasons": untrusted_json,
        "disclosure": untrusted_json,
        "extra": untrusted_json,
    },
)
model_outputs = st.one_of(
    st.text(max_size=80),
    untrusted_json,
    draft_like,
    draft_like.map(json.dumps),
    draft_like.map(lambda draft: f"```json\n{json.dumps(draft)}\n```"),
    st.lists(
        st.one_of(
            st.text(max_size=20),
            st.fixed_dictionaries({"type": st.just("text"), "text": untrusted_json}),
        ),
        max_size=4,
    ),
    st.integers(min_value=1, max_value=60).map(lambda depth: "[" * depth * 1000),
)


@given(output=model_outputs, as_message=st.booleans())
def test_untrusted_model_output_is_a_draft_or_a_value_error(output, as_message: bool) -> None:
    valid_content = isinstance(output, str) or (
        isinstance(output, list) and all(isinstance(item, str | dict) for item in output)
    )
    result = AIMessage(content=output) if as_message and valid_content else output

    try:
        draft = LLMExplanationEngine._validate(result)
    except ValueError:
        return
    assert isinstance(draft, ExplanationDraft)
    assert draft.summary


async def test_unicode_expansion_beyond_the_disclosure_limit_fails_closed() -> None:
    context_ = explanation_context(policies=[deny("selected_action")])
    assert context_.decision is not None
    # Each U+FDFA expands to 18 characters under NFKC normalization.
    context_ = evolve(context_, decision__selected_action="\ufdfa" * 4000)

    with pytest.raises(ValueError, match="text size limit"):
        await StructuredExplanationEngine().explain(context_)


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (AIMessage(content=[{"type": "image_url", "image_url": {"url": "data:,"}}]), "non-text"),
        (AIMessage(content=[{"type": "text", "text": "x" * 17000}]), "size limit"),
        ({"summary": "x" * 17000}, "size limit"),
        ({"summary": object()}, "schema validation"),
    ],
    ids=["non-text-block", "oversized-blocks", "oversized-mapping", "unserializable-mapping"],
)
async def test_llm_engine_rejects_unusable_structured_output(
    response: object, message: str
) -> None:
    engine = LLMExplanationEngine(
        LLMExplanationEngineConfig(model=model_returning(response), enabled=True)
    )

    with pytest.raises(ValueError, match=message):
        await engine.explain(explanation_context())


async def test_llm_prompt_size_is_bounded_before_calling_the_model() -> None:
    context_ = explanation_context()
    assert context_.decision is not None
    context_ = evolve(
        context_,
        decision__candidate_actions=(
            *context_.decision.candidate_actions,
            *(f"option-{index}-{'a' * 4000}" for index in range(10)),
        ),
    )
    calls: list[str] = []

    def respond(prompt: str) -> str:
        calls.append(prompt)
        return APPROVED_JSON

    with pytest.raises(ValueError, match="prompt exceeds the size limit"):
        await LLMExplanationEngine(
            LLMExplanationEngineConfig(model=RunnableLambda(respond), enabled=True)
        ).explain(context_)
    assert calls == []


async def test_denied_factor_values_are_withheld_from_every_section() -> None:
    secret = "RISK_VALUE_SECRET_17"
    context_ = explanation_context(policies=[deny("factor_values")])
    assert context_.decision is not None
    context_ = evolve(
        context_,
        decision__factors__0__value=secret,
        decision__candidate_actions=(*context_.decision.candidate_actions, secret),
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert secret not in result.model_dump_json()
    assert APPROVED_REASON in result.reasons
    assert not any(reason.startswith("Factor") for reason in result.reasons)


async def test_only_private_memory_identifiers_are_withheld_from_other_text() -> None:
    context_ = explanation_context()
    assert context_.decision is not None
    ctx = context_.execution.context
    context_ = evolve(
        context_,
        execution__memory=(
            *context_.execution.memory,
            MemoryReference(
                context=ctx,
                memory_id="PRIVATE_MEMORY_ID",
                operation=MemoryOperation.READ,
                private=True,
            ),
            MemoryReference(
                context=ctx, memory_id="AUTO_APPROVE", operation=MemoryOperation.READ, private=False
            ),
        ),
        decision__candidate_actions=(*context_.decision.candidate_actions, "PRIVATE_MEMORY_ID"),
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert "PRIVATE_MEMORY_ID" not in result.model_dump_json()
    assert "Alternatives considered: AUTO_APPROVE." in result.reasons


async def test_denied_metadata_is_withheld_from_source_references_without_a_decision() -> None:
    secret = "SOURCE_METADATA_SECRET_5"
    ctx = context(thread_id=secret)
    evidence = Evidence(
        context=ctx,
        evidence_type="tool_result",
        source=SourceReference(
            source_id="source", source_type="document", metadata={"dataset": secret}
        ),
    )
    context_ = ExplanationContext(
        execution=execution(ctx),
        evidence=[evidence],
        policies=[deny("metadata").model_copy(update={"context": ctx})],
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert secret not in result.model_dump_json()
    assert result.context.thread_id is None
    assert result.metadata == {}


async def test_invisible_denied_metadata_does_not_withhold_unrelated_text() -> None:
    context_ = with_shared_context(
        explanation_context(policies=[deny("metadata")]), metadata__marker="\u200b"
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert result.summary == APPROVED_SUMMARY
    assert APPROVED_REASON in result.reasons


async def test_placeholder_avoids_a_denied_value() -> None:
    context_ = explanation_context(policies=[deny("audience", "selected_action")])
    assert context_.decision is not None
    context_ = evolve(
        context_,
        decision__selected_action="withheld",
        decision__candidate_actions=("withheld", "AUTO_APPROVE"),
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert result.audience == "*"
    assert "withheld" not in result.summary


async def test_explanation_fails_closed_when_no_placeholder_is_safe() -> None:
    context_ = explanation_context(
        policies=[deny("audience", "selected_action", "candidate_actions")]
    )
    assert context_.decision is not None
    context_ = evolve(
        context_,
        decision__selected_action="withheld",
        decision__candidate_actions=("withheld", "*", "?"),
    )

    with pytest.raises(ValueError, match="placeholder"):
        await StructuredExplanationEngine().explain(context_)


async def test_denied_values_are_replaced_inside_metadata_lists() -> None:
    context_ = with_shared_context(
        explanation_context(policies=[deny("selected_action")]),
        metadata__routes=["HUMAN_REVIEW", "visible"],
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert result.context.metadata["routes"] == ("[withheld]", "visible")


async def test_factor_reason_that_reassembles_a_denied_value_is_dropped() -> None:
    context_ = explanation_context(policies=[deny("selected_action")])
    assert context_.decision is not None
    context_ = evolve(
        context_,
        decision__selected_action="riskwas091",
        decision__candidate_actions=("AUTO_APPROVE", "riskwas091"),
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert "Factor risk was 0.91." not in result.reasons
    assert "Factor threshold was 0.8." in result.reasons


async def test_fixed_text_that_repeats_a_denied_value_is_not_emitted() -> None:
    ctx = context(metadata={"note": "No decision was recorded"})
    context_ = ExplanationContext(
        execution=execution(ctx), policies=[deny("context").model_copy(update={"context": ctx})]
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert result.reasons == ()
    assert "no decision" not in result.summary.casefold()


async def test_missing_decision_summary_omits_a_denied_status() -> None:
    ctx = context()
    context_ = ExplanationContext(
        execution=execution(ctx),
        policies=[deny("execution_status").model_copy(update={"context": ctx})],
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert result.summary == "No decision was recorded."


async def test_attribution_is_explained_without_a_decision() -> None:
    context_ = with_attribution(ExplanationContext(execution=execution()))

    result = await StructuredExplanationEngine().explain(context_)

    assert [item.factor_id for item in result.contributing_factors] == [
        "negative",
        "large",
        "small",
    ]


async def test_evidence_contributions_are_withheld_with_confidence() -> None:
    context_ = explanation_context(policies=[deny("confidence")])
    assert context_.decision is not None
    attribution = AttributionResult(
        context=context_.execution.context,
        subject_id=context_.decision.id,
        method="test",
        contributions=[
            AttributionContribution(
                factor_id=str(context_.evidence[0].id), factor_type="evidence", score=0.7
            ),
            AttributionContribution(factor_id="risk", factor_type="decision_factor", score=0.4),
        ],
    )
    context_ = evolve(context_, attribution=attribution)

    result = await StructuredExplanationEngine().explain(context_)

    assert [item.factor_id for item in result.contributing_factors] == ["risk"]


async def test_contribution_naming_a_denied_action_is_dropped() -> None:
    context_ = with_attribution(explanation_context(policies=[deny("selected_action")]))
    assert context_.attribution is not None
    context_ = evolve(
        context_,
        attribution__contributions=(
            *context_.attribution.contributions,
            AttributionContribution(factor_id="HUMAN_REVIEW", factor_type="t", score=0.2),
        ),
    )

    result = await StructuredExplanationEngine().explain(context_)

    assert [item.factor_id for item in result.contributing_factors] == [
        "negative",
        "large",
        "small",
    ]


class CapturingEngine(ExplanationEngine):
    def __init__(self, result: Explanation | None = None) -> None:
        self.contexts: list[ExplanationContext] = []
        self.result = result

    async def explain(self, context: ExplanationContext) -> Explanation:
        self.contexts.append(context)
        if self.result is not None:
            return self.result
        return await StructuredExplanationEngine().explain(context)


async def explain_with_custom_engine(
    context_: ExplanationContext, engine: CapturingEngine
) -> Explanation:
    runtime = XAIRuntime(XAIConfig(application_id="app", tenant_id="tenant"))
    runtime.register(engine)
    return await runtime.explain(context_)


async def test_custom_engine_is_not_called_when_execution_status_is_denied() -> None:
    engine = CapturingEngine()

    with pytest.raises(XAIInstrumentationError):
        await explain_with_custom_engine(
            explanation_context(policies=[deny("execution_status")]), engine
        )

    assert engine.contexts == []


async def test_custom_engine_receives_epoch_timestamps_when_timestamps_are_denied() -> None:
    engine = CapturingEngine()

    await explain_with_custom_engine(explanation_context(policies=[deny("timestamp")]), engine)

    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    received = engine.contexts[0]
    assert received.execution.timestamp == epoch
    assert received.execution.started_at == epoch
    assert received.decision is not None
    assert received.decision.timestamp == epoch


async def test_custom_engine_is_not_called_when_no_timestamp_is_representable() -> None:
    engine = CapturingEngine()
    context_ = explanation_context(policies=[deny("timestamp", "selected_action")])
    assert context_.decision is not None
    context_ = evolve(context_, decision__selected_action="1970-01-01")

    with pytest.raises(XAIInstrumentationError):
        await explain_with_custom_engine(context_, engine)

    assert engine.contexts == []


async def test_custom_engine_receives_no_decision_when_none_was_recorded() -> None:
    engine = CapturingEngine()

    await explain_with_custom_engine(ExplanationContext(execution=execution()), engine)

    assert engine.contexts[0].decision is None


async def test_custom_engine_context_drops_items_that_repeat_withheld_values() -> None:
    engine = CapturingEngine()
    context_ = explanation_context(policies=[deny("selected_action")])
    assert context_.decision is not None
    context_ = evolve(
        context_, decision__selected_action="tool_result", decision__factors__1__name="tool_result"
    )

    await explain_with_custom_engine(context_, engine)

    received = engine.contexts[0]
    assert received.decision is not None
    assert [factor.name for factor in received.decision.factors] == ["risk"]
    assert [item.id for item in received.evidence] == [context_.evidence[1].id]
    assert "tool_result" not in received.model_dump_json()


async def test_custom_engine_context_omits_evidence_linked_to_withheld_factors() -> None:
    engine = CapturingEngine()
    context_ = explanation_context(policies=[deny("contributing_factors")])

    await explain_with_custom_engine(context_, engine)

    received = engine.contexts[0]
    assert received.attribution is None
    assert received.decision is not None
    assert received.decision.factors == ()
    # The computed attribution scores both evidence items, so both identifiers are withheld.
    assert received.evidence == ()


async def test_custom_engine_context_is_fully_scrubbed_in_related_mode() -> None:
    context_ = explanation_context(
        policies=[related("selected_action")],
    )
    approved = await StructuredExplanationEngine().explain(context_)

    received = _filtered_engine_context(context_, approved)

    assert received.decision is None
    assert received.evidence == ()
    assert received.attribution is None
    assert received.policies == ()
    assert received.execution.context == approved.context
    assert received.execution.metadata == {}
    assert received.execution.nodes == ()
    assert "HUMAN_REVIEW" not in received.model_dump_json()


async def test_custom_engine_context_drops_denied_metadata_and_evidence() -> None:
    context_ = explanation_context(
        policies=[deny("metadata", "supporting_evidence")],
    )
    approved = await StructuredExplanationEngine().explain(context_)

    received = _filtered_engine_context(context_, approved)

    assert received.execution.metadata == {}
    assert received.evidence == ()
    assert received.decision is not None
    assert received.decision.evidence_ids == ()


async def test_custom_engine_output_rejects_invented_summary() -> None:
    approved = await StructuredExplanationEngine().explain(explanation_context())
    invented = approved.model_copy(update={"summary": "The payment was approved."})

    with pytest.raises(ValueError, match="not authorized"):
        _enforce_custom_output(invented, approved)


async def test_custom_engine_must_return_an_explanation() -> None:
    engine = CapturingEngine(
        result={"summary": APPROVED_SUMMARY}  # pyrefly: ignore[bad-argument-type]
    )

    with pytest.raises(XAIInstrumentationError):
        await explain_with_custom_engine(explanation_context(), engine)


async def test_custom_engine_context_rejects_an_approval_that_names_withheld_values() -> None:
    context_ = explanation_context(policies=[deny("selected_action")])
    approved = await StructuredExplanationEngine().explain(context_)
    forged = approved.model_copy(update={"audience": "HUMAN_REVIEW"})

    with pytest.raises(ValueError, match="safely represented"):
        _filtered_engine_context(context_, forged)


async def test_custom_engine_context_without_attribution_stays_empty() -> None:
    context_ = explanation_context()
    approved = await StructuredExplanationEngine().explain(context_)

    assert _filtered_engine_context(context_, approved).attribution is None


# Values from which a withheld HUMAN_REVIEW action can be inferred under partial disclosure.
INFERENCE_CLUES = (
    "HUMAN_REVIEW",
    "AUTO_APPROVE",
    "routing",
    "risk",
    "0.91",
    "threshold",
    "Policy requires review above 0.8.",
    "Fraud detector scored the transaction 0.91.",
)


def related(*fields: str, audience: str | None = None) -> PolicyDecision:
    return PolicyDecision(
        context=context(),
        policy_id="test",
        action=PolicyAction.EXPOSE,
        allowed=True,
        denied_fields=set(fields),
        audience=audience,
    )


async def test_whole_explanation_withholding_is_default_when_a_field_is_denied() -> None:
    policy = related("selected_action")
    assert policy.withhold_related

    result = await StructuredExplanationEngine().explain(
        explanation_context(audience="end_user", policies=[policy])
    )

    assert result.summary == "Explanation withheld by policy."
    assert result.reasons == ()
    assert result.supporting_evidence == ()
    assert result.contributing_factors == ()
    assert result.metadata == {}
    assert result.context.tenant_id == "[withheld]"


async def test_whole_explanation_withholding_removes_metadata_and_policy_reasons() -> None:
    secret = "INFERENCE_SECRET_85731"
    context_ = explanation_context(
        policies=[related("selected_action").model_copy(update={"reason": secret})]
    )
    context_ = evolve(context_, execution__metadata__note=secret, evidence__0__summary=secret)
    context_ = with_shared_context(context_, metadata__note=secret)

    result = await StructuredExplanationEngine().explain(context_)

    assert secret not in result.model_dump_json()
    assert result.disclosure == ("Explanation details are withheld by policy.",)


async def test_explicit_partial_disclosure_can_expose_inference_clues() -> None:
    # Opting out is supported, but must be an explicit policy decision.
    result = await StructuredExplanationEngine().explain(
        with_attribution(
            explanation_context(
                policies=[deny("selected_action").model_copy(update={"withhold_related": False})]
            )
        )
    )

    rendered = result.model_dump_json()
    assert "HUMAN_REVIEW" not in rendered
    assert "risk" in rendered


@pytest.mark.parametrize(
    "policy",
    [
        related("selected_action"),
        related("evidence_descriptions"),
        deny(allowed=False).model_copy(update={"withhold_related": True}),
        deny(allow_only={"summary", "reasons"}).model_copy(update={"withhold_related": True}),
    ],
    ids=["denied-action", "denied-other-field", "denied-all", "allow-list"],
)
async def test_withhold_related_removes_every_inference_clue(policy: PolicyDecision) -> None:
    context_ = with_attribution(explanation_context(audience="end_user", policies=[policy]))

    result = await StructuredExplanationEngine().explain(context_)

    rendered = result.model_dump_json()
    for clue in INFERENCE_CLUES:
        assert clue not in rendered
    assert result.reasons == ()
    assert result.contributing_factors == ()
    assert result.supporting_evidence == ()
    assert result.metadata == {}


async def test_withhold_related_spans_policies_and_keeps_the_generic_summary() -> None:
    # The flag on one policy combines with a restriction from another.
    flag_only = deny().model_copy(update={"withhold_related": True})
    context_ = explanation_context(policies=[flag_only, deny("confidence")])

    result = await StructuredExplanationEngine().explain(context_)

    assert result.summary == "Explanation withheld by policy."
    for clue in INFERENCE_CLUES:
        assert clue not in result.model_dump_json()


@pytest.mark.parametrize(
    "policies",
    [
        [deny().model_copy(update={"withhold_related": True})],
        [
            deny("raw_content", "private_memory", "content_reference").model_copy(
                update={"withhold_related": True}
            )
        ],
        [related("selected_action", audience="operator")],
    ],
    ids=["no-restriction", "only-built-in-defaults", "other-audience"],
)
async def test_withhold_related_preserves_unrestricted_explanations(
    policies: list[PolicyDecision],
) -> None:
    baseline = await StructuredExplanationEngine().explain(explanation_context())

    result = await StructuredExplanationEngine().explain(explanation_context(policies=policies))

    assert result.summary == baseline.summary
    assert result.reasons == baseline.reasons
    assert len(result.supporting_evidence) == len(baseline.supporting_evidence)


async def test_withhold_related_keeps_clues_out_of_llm_prompts_and_output() -> None:
    prompts: list[str] = []

    def leaky(prompt: str) -> str:
        prompts.append(prompt)
        return json.dumps(
            {"summary": "The decision was recorded.", "reasons": ["Factor risk was 0.91."]}
        )

    engine = LLMExplanationEngine(
        LLMExplanationEngineConfig(model=RunnableLambda(leaky), enabled=True)
    )
    context_ = explanation_context(audience="end_user", policies=[related("selected_action")])

    result = await engine.explain(context_)

    assert prompts == []
    assert result.summary == "Explanation withheld by policy."


@pytest.mark.parametrize(
    ("first", "second", "hidden", "shown"),
    [
        (deny(), deny("reasons"), {"reasons"}, {"supporting_evidence"}),
        (
            deny(allow_only={"reasons", "supporting_evidence", "selected_action"}),
            deny("supporting_evidence"),
            {"supporting_evidence", "contributing_factors"},
            {"reasons"},
        ),
        (deny(allowed=False), deny(allow_only=set(SECTIONS)), set(SECTIONS), set()),
    ],
    ids=["allow-all-vs-deny", "allow-list-vs-deny", "denied-vs-allow-list"],
)
async def test_conflicting_policies_resolve_to_the_most_restrictive_in_any_order(
    first: PolicyDecision, second: PolicyDecision, hidden: set[str], shown: set[str]
) -> None:
    base = with_attribution(explanation_context())
    outputs = []
    for policies in ([first, second], [second, first]):
        result = await StructuredExplanationEngine().explain(
            base.model_copy(
                update={
                    "policies": [
                        policy.model_copy(update={"context": base.execution.context})
                        for policy in policies
                    ]
                }
            )
        )
        outputs.append(result.model_dump(exclude={"id", "timestamp"}))
        for field in hidden:
            assert getattr(result, field) == ()
        for field in shown:
            assert getattr(result, field)

    assert outputs[0] == outputs[1]
