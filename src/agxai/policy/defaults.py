"""Conservative default capture and exposure policies."""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import re
from collections.abc import Mapping
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from functools import lru_cache
from pathlib import PurePath
from uuid import UUID

from pydantic import BaseModel, JsonValue

from ..core.contracts import CapturePolicy, PolicyProvider
from ..core.models import (
    CanonicalEvent,
    DecisionFactor,
    ExplanationContext,
    PolicyAction,
    PolicyDecision,
    StateChange,
)

REDACTED = "[not captured]"
"""The value recorded in place of sensitive data."""
logger = logging.getLogger(__name__)
_MAX_DEPTH = 32
_SENSITIVE_NAMES = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth",
        "auth_token",
        "authorization",
        "bearer",
        "client_secret",
        "connection_string",
        "cookie",
        "credential",
        "credentials",
        "dsn",
        # ``GitHubPat`` splits into ``git_hub_pat`` at its camelCase boundaries.
        "git_hub_pat",
        "github_pat",
        "jwt",
        "passphrase",
        "passwd",
        "password",
        "personal_access_token",
        "private_key",
        "refresh_token",
        "secret",
        "secret_access_key",
        "secret_key",
        "session_token",
        "set_cookie",
        "token",
    }
)
_SENSITIVE_SUFFIXES = tuple(f"_{name}" for name in _SENSITIVE_NAMES)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SENSITIVE_HEADER = re.compile(
    r"""(?i)(\b(?:authorization|proxy[-_ ]?authorization|(?:set[-_ ]?)?cookie)\b"""
    r"""["']?[ \t]*:[ \t]*)[^\r\n]*"""
)
# Text assignments use the same credential names as mapping keys, so a name that
# is withheld as a key is also withheld in ``NAME=value`` text.
_ASSIGNMENT_NAMES = "|".join(
    name.replace("_", "[-_ ]?") for name in sorted(_SENSITIVE_NAMES, key=lambda n: (-len(n), n))
)
_ASSIGNMENT = re.compile(
    r"""(?i)((?<![A-Za-z0-9_-])(?:[A-Za-z0-9]*[-_])*"""
    rf"""(?:{_ASSIGNMENT_NAMES})\b["']?\s*[:=]\s*"""
    r"""(?:(?:bearer|basic|token|jwt|api[-_]?key)\s+)?)"""
    r"""("(?:\\[\s\S]|[^"\\])*(?:"|\\?$)|'(?:\\[\s\S]|[^'\\])*(?:'|\\?$)|"""
    r"""\[not captured\]|[^\s,;&"'<>]+)"""
)
_AUTH_SCHEME = re.compile(r"(?i)\b(bearer|basic)\s+([a-z0-9._~+/\-=]{4,})")
# The lookbehinds let a match start only at the beginning of a character run, so
# scanning untrusted text stays linear (CWE-1333); `\b` allowed a start at every
# word boundary, and each start rescanned the rest of the run.
_URL_PASSWORD = re.compile(r"(?i)((?<![a-z0-9+.-])[a-z][a-z0-9+.-]*://[^\s/:@]+:)([^@\s/]+)(@)")
_API_KEY = re.compile(r"(?i)\b(?:sk|pk)-[a-z0-9_-]{8,}\b")
_EMAIL = re.compile(
    r"(?i)(?<![a-z0-9.!#$%&'*+/=?^_`{|}~-])[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}\b"
)
_PHONE = re.compile(r"(?<!\w)(?:\+\d[\d .()-]{7,}\d|\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4})(?!\w)")


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Redactor:
    """Deterministic credential minimization, optionally extended with more rules.

    Every redactor withholds obvious credentials: values under keys accepted by
    `is_sensitive_key`, credential assignments, authorization values, URL
    passwords, and common API-key shapes. The optional rules add best-effort
    email and phone-number patterns and trusted, caller-supplied regular
    expressions. `XAIRuntime` builds one from its `XAIConfig`.

    Pattern matching cannot identify every secret or piece of personal data;
    configure capture and disclosure accordingly.

    Raises:
        ValueError: If a pattern is not a valid regular expression.
    """

    redact_emails: bool = False
    redact_phone_numbers: bool = False
    patterns: tuple[str, ...] = ()
    _compiled: tuple[re.Pattern[str], ...] = dataclasses.field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "patterns", tuple(self.patterns))
        object.__setattr__(self, "_compiled", _compile(self.patterns))

    def value(self, value: object) -> JsonValue:
        """Convert a value to JSON-safe data while withholding credentials.

        Mappings, sequences, sets, Pydantic models, dataclasses, and exception
        arguments are converted recursively. Unsupported objects are
        represented by a type-only marker, never by their representation.
        Cycles and excessive nesting are bounded.
        """
        return _sanitize(value, 0, set(), self)

    def mapping[Key](self, value: Mapping[Key, object]) -> dict[str, JsonValue]:
        """Sanitize a mapping with `value`, returning string keys."""
        return _sanitize_mapping(value, 0, {id(value)}, self)

    def model[ModelT: BaseModel](self, model: ModelT) -> ModelT:
        """Validate and credential-minimize a copy of a canonical model.

        Raises:
            ValueError: If the model fails validation or contains a cycle.
        """
        try:
            return _sanitize_model(model, 0, set(), self)
        except Exception:
            raise ValueError(f"{type(model).__name__} failed validation or sanitization") from None


@lru_cache(maxsize=256)
def _compile(patterns: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    try:
        return tuple(re.compile(pattern) for pattern in patterns)
    except re.error as exc:
        raise ValueError("invalid redaction pattern") from exc


_DEFAULT = Redactor()


def _redact_text(value: str, options: Redactor) -> str:
    def redact_assignment(match: re.Match[str]) -> str:
        captured = match[2]
        if captured.startswith(("'", '"')):
            return f"{match[1]}{captured[0]}{REDACTED}{captured[0]}"
        return match[0] if captured == REDACTED else f"{match[1]}{REDACTED}"

    value = _URL_PASSWORD.sub(lambda match: f"{match[1]}{REDACTED}{match[3]}", value)
    value = _SENSITIVE_HEADER.sub(lambda match: f"{match[1]}{REDACTED}", value)
    value = _ASSIGNMENT.sub(redact_assignment, value)
    value = _AUTH_SCHEME.sub(lambda match: f"{match[1]} {REDACTED}", value)
    value = _API_KEY.sub(REDACTED, value)
    if options.redact_emails:
        value = _EMAIL.sub(REDACTED, value)
    if options.redact_phone_numbers:
        value = _PHONE.sub(REDACTED, value)
    for pattern in options._compiled:
        value = REDACTED.join(pattern.sub(REDACTED, part) for part in value.split(REDACTED))
    return value


@lru_cache(maxsize=4096)
def is_sensitive_key(key: str) -> bool:
    """Return whether a mapping key names an obvious credential.

    Keys are normalized (``-`` and spaces become ``_``; case is ignored), both
    with and without a ``_`` at each camelCase boundary, and every
    dot-separated segment is checked: a segment matches when it equals a
    credential name or ends with ``_<name>``. ``Set-Cookie``, ``x-api-key``,
    ``OPENAI_API_KEY``, ``accessToken``, ``basic_auth``,
    ``headers.authorization``, ``AWS_SECRET_ACCESS_KEY``, ``GITHUB_PAT``, and
    ``GitHubPat`` all match; ``token_usage``, ``max_tokens``, ``author``,
    ``oauth_provider``, ``monkey``, and ``keyboard`` do not.
    """
    return any(
        segment in _SENSITIVE_NAMES or segment.endswith(_SENSITIVE_SUFFIXES)
        for spelling in (_CAMEL_BOUNDARY.sub("_", key), key)
        for segment in spelling.casefold().replace("-", "_").replace(" ", "_").split(".")
    )


def sanitize_value(value: object) -> JsonValue:
    """Convert a value to JSON-safe data with the default `Redactor`.

    Use a configured `Redactor` to add email, phone-number, or custom rules.
    """
    return _DEFAULT.value(value)


def sanitize_mapping[Key](value: Mapping[Key, object]) -> dict[str, JsonValue]:
    """Sanitize a mapping with the default `Redactor`, returning string keys."""
    return _DEFAULT.mapping(value)


def _sanitize_mapping[Key](
    value: Mapping[Key, object], depth: int, active: set[int], options: Redactor
) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    try:
        for key, item in value.items():
            sensitive = False
            if isinstance(key, str | int | float | bool | UUID):
                raw = str(key)
                name = _redact_text(raw, options)
                # Classify the original key as well: redacting first can rewrite
                # "Bearer Token" so it no longer looks sensitive (CWE-532).
                sensitive = is_sensitive_key(raw)
            else:
                name = f"<unsupported key: {type(key).__name__}>"
            result[name] = (
                REDACTED
                if sensitive or is_sensitive_key(name)
                else _sanitize(item, depth + 1, active, options)
            )
    except Exception:
        logger.warning("Could not sanitize a mapping; its contents were withheld")
        return {"[unserializable mapping]": REDACTED}
    return result


def _sanitize(value: object, depth: int, active: set[int], options: Redactor) -> JsonValue:
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, str):
        return _redact_text(value, options)
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, UUID | Decimal | PurePath):
        return _redact_text(str(value), options)
    if isinstance(value, bytes | bytearray | memoryview):
        return f"<{len(value)} bytes>"
    if depth >= _MAX_DEPTH:
        return "[max depth exceeded]"
    if id(value) in active:
        return "[circular reference]"
    active.add(id(value))
    try:
        return _sanitize_container(value, depth, active, options)
    finally:
        active.discard(id(value))


def _sanitize_container(
    value: object, depth: int, active: set[int], options: Redactor
) -> JsonValue:
    if isinstance(value, Mapping):
        return _sanitize_mapping(value, depth, active, options)
    if isinstance(value, list | tuple):
        return [_sanitize(item, depth + 1, active, options) for item in value]
    if isinstance(value, set | frozenset):
        return sorted(
            (_sanitize(item, depth + 1, active, options) for item in value),
            key=lambda item: json.dumps(item, sort_keys=True),
        )
    if isinstance(value, BaseException):
        parts = [_sanitize(item, depth + 1, active, options) for item in value.args]
        return " ".join(
            item if isinstance(item, str) else json.dumps(item, sort_keys=True) for item in parts
        )
    if isinstance(value, BaseModel):
        try:
            dumped = value.model_dump(mode="python", warnings="none")
        except Exception:
            logger.warning(
                "Could not serialize %s; its contents were withheld", type(value).__name__
            )
            return f"<unserializable: {type(value).__name__}>"
        return _sanitize_mapping(dumped, depth, active, options)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        try:
            fields = {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
        except Exception:
            logger.warning(
                "Could not serialize %s; its contents were withheld", type(value).__name__
            )
            return f"<unserializable: {type(value).__name__}>"
        return _sanitize_mapping(fields, depth, active, options)
    name = value.__name__ if isinstance(value, type) else type(value).__name__
    return f"<unsupported: {name}>"


def sanitize_model[ModelT: BaseModel](model: ModelT) -> ModelT:
    """Validate and credential-minimize a copy of a canonical model with the default `Redactor`."""
    return _DEFAULT.model(model)


def _sanitize_model[ModelT: BaseModel](
    model: ModelT, depth: int, active: set[int], options: Redactor
) -> ModelT:
    if depth >= _MAX_DEPTH or id(model) in active:
        raise ValueError("canonical model contains a cycle or excessive nesting")
    active.add(id(model))
    try:
        model_type: type[ModelT] = model.__class__
        values: dict[str, object] = {}
        for name in model_type.model_fields:
            value = getattr(model, name)
            if (
                name == "metadata"
                or (isinstance(model, DecisionFactor) and name == "value")
                or (isinstance(model, StateChange) and name in {"before", "after"})
            ):
                values[name] = _sanitize(value, 0, set(), options)
            else:
                values[name] = _sanitize_model_member(value, depth + 1, active, options)
        if isinstance(model, DecisionFactor) and is_sensitive_key(model.name):
            values["value"] = REDACTED
        return model_type.model_validate(values)
    finally:
        active.remove(id(model))


def _sanitize_model_member(
    value: object, depth: int, active: set[int], options: Redactor
) -> object:
    if depth >= _MAX_DEPTH:
        raise ValueError("canonical model contains excessive nesting")
    if isinstance(value, BaseModel):
        return _sanitize_model(value, depth, active, options)
    if isinstance(value, Mapping):
        return _sanitize_mapping(value, 0, {id(value)}, options)
    if isinstance(value, list | tuple | frozenset):
        if id(value) in active:
            raise ValueError("canonical model contains a cycle")
        active.add(id(value))
        try:
            items = [_sanitize_model_member(item, depth + 1, active, options) for item in value]
            if isinstance(value, list):
                return items
            if isinstance(value, tuple):
                return tuple(items)
            return frozenset(items)
        finally:
            active.remove(id(value))
    if isinstance(value, Enum | UUID | date | datetime | time | bool | int | float):
        return value
    return _sanitize(value, 0, set(), options)


class DefaultCapturePolicy(CapturePolicy):
    """Allow every canonical event; values are credential-minimized before capture."""

    async def evaluate(self, event: CanonicalEvent) -> PolicyDecision:
        """Allow ``event`` to be stored and emitted."""
        return PolicyDecision(
            context=event.context,
            policy_id="default-capture",
            action=PolicyAction.CAPTURE,
            allowed=True,
            reason="Canonical metadata capture is allowed after credential minimization.",
        )


class DefaultPolicyProvider(PolicyProvider):
    """Apply default restrictions on private memory and raw content.

    Built-in engines do not deliberately include these fields in explanations
    or model prompts. They may inspect private memory identifiers and
    references to filter known restricted values from other fields. To withhold
    whole explanation sections from an audience, deny ``reasons``,
    ``contributing_factors``, or ``supporting_evidence`` in your own provider.
    """

    async def evaluate(self, context: ExplanationContext) -> PolicyDecision:
        """Allow exposure to ``context.audience`` except raw and private fields."""
        return PolicyDecision(
            context=context.execution.context,
            policy_id="default-exposure",
            action=PolicyAction.EXPOSE,
            allowed=True,
            audience=context.audience,
            denied_fields={"private_memory", "raw_content", "content_reference"},
            withhold_related=False,
            reason="Private memory and raw content are withheld by default.",
        )
