import dataclasses
import json
import logging
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime, time
from decimal import Decimal
from enum import Enum, IntEnum
from pathlib import PurePosixPath
from time import perf_counter
from typing import cast
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel

from agxai import PolicyAction
from agxai.core import ExecutionStartedEvent, ExplanationContext
from agxai.policy import (
    REDACTED,
    DefaultCapturePolicy,
    DefaultPolicyProvider,
    Redactor,
    is_sensitive_key,
    sanitize_mapping,
    sanitize_model,
    sanitize_value,
)
from tests.helpers import context, execution


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "Password",
        "api_key",
        "apiKey",
        "APIKey",
        "x-api-key",
        "OPENAI_API_KEY",
        "Authorization",
        "headers.authorization",
        "Set-Cookie",
        "cookie",
        "access_token",
        "accessToken",
        "refresh_token",
        "id_token",
        "clientSecret",
        "client secret",
        "db_password",
        "private_key",
        "secret",
        "database_dsn",
        "connection_string",
        "credentials",
        "auth",
        "basic_auth",
        "proxyAuth",
        "jwt",
        "session_jwt",
    ],
)
def test_credential_keys_are_sensitive(key: str) -> None:
    assert is_sensitive_key(key)


@pytest.mark.parametrize(
    "key",
    [
        "token_usage",
        "max_tokens",
        "input_tokens",
        "messages",
        "tool_calls",
        "keyword",
        "passage",
        "secretary",
        "author",
        "oauth_provider",
        "auth_method",
        "authored_by",
        "risk_score",
        "usage_metadata",
    ],
)
def test_ordinary_keys_are_not_sensitive(key: str) -> None:
    assert not is_sensitive_key(key)


class Color(Enum):
    RED = "red"


class Level(IntEnum):
    HIGH = 3


class Credentials(BaseModel):
    user: str
    api_key: str


class Unserializable(BaseModel):
    def model_dump(self, **kwargs: object) -> dict:
        raise RuntimeError("cannot dump")


@dataclasses.dataclass
class Point:
    x: int
    password: str


def test_values_are_converted_to_json_safe_data() -> None:
    moment = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    identifier = UUID(int=1)
    captured = sanitize_value(
        {
            "enum": Color.RED,
            "int_enum": Level.HIGH,
            "nan": float("nan"),
            "inf": float("inf"),
            "finite": 1.5,
            "datetime": moment,
            "date": date(2026, 1, 2),
            "time": time(3, 4),
            "uuid": identifier,
            "decimal": Decimal("1.10"),
            "path": PurePosixPath("/tmp/report.txt"),
            "bytes": b"\x00\x01\x02",
            "set": {"b", "a"},
            "tuple": (1, "two"),
            "model": Credentials(user="ana", api_key="sk-live"),
            "dataclass": Point(x=1, password="hunter2"),
            "class": Point,
            "object": object.__new__(Unserializable),
        }
    )

    assert isinstance(captured, dict)
    assert captured["enum"] == "red"
    assert captured["int_enum"] == 3
    assert captured["nan"] == "nan"
    assert captured["inf"] == "inf"
    assert captured["finite"] == 1.5
    assert captured["datetime"] == moment.isoformat()
    assert captured["date"] == "2026-01-02"
    assert captured["time"] == "03:04:00"
    assert captured["uuid"] == str(identifier)
    assert captured["decimal"] == "1.10"
    assert captured["path"] == "/tmp/report.txt"
    assert captured["bytes"] == "<3 bytes>"
    assert captured["set"] == ["a", "b"]
    assert captured["tuple"] == [1, "two"]
    assert captured["model"] == {"user": "ana", "api_key": REDACTED}
    assert captured["dataclass"] == {"x": 1, "password": REDACTED}
    assert "Point" in str(captured["class"])
    assert "Unserializable" in str(captured["object"])
    json.dumps(captured)


def test_cycles_and_deep_nesting_are_bounded() -> None:
    cyclic: dict[str, object] = {"name": "root"}
    cyclic["self"] = cyclic
    deep: list[object] = []
    cursor = deep
    for _ in range(50):
        child: list[object] = []
        cursor.append(child)
        cursor = child

    assert sanitize_value(cyclic) == {"name": "root", "self": "[circular reference]"}
    assert "[max depth exceeded]" in json.dumps(sanitize_value(deep))


def test_shared_references_are_not_mistaken_for_cycles() -> None:
    shared = {"value": 1}

    assert sanitize_value([shared, shared]) == [{"value": 1}, {"value": 1}]


def test_mapping_keys_become_strings_and_credentials_are_withheld() -> None:
    assert sanitize_mapping({1: "one", "nested": {"token": "abc", "safe": True}}) == {
        "1": "one",
        "nested": {"token": REDACTED, "safe": True},
    }


@pytest.mark.parametrize("key", ["Bearer Token", "Basic Auth"])
def test_keys_rewritten_by_redaction_are_still_classified_as_sensitive(key: str) -> None:
    cleaned = sanitize_mapping({key: "eyJhbGciOiJIUzI1NiJ9.e30.c2ln"})

    assert list(cleaned.values()) == [REDACTED]


@pytest.mark.parametrize("text", ["a." * 40000, "x@" + "a." * 40000], ids=["url", "email"])
def test_redaction_scans_long_untrusted_text_in_linear_time(text: str) -> None:
    # `\b`-anchored URL and email patterns took quadratic time here (CWE-1333).
    started = perf_counter()
    Redactor(redact_emails=True).value(text)

    assert perf_counter() - started < 1


def test_credentials_in_strings_urls_exceptions_and_object_representations_are_redacted() -> None:
    class UnsafeRepresentation:
        def __repr__(self) -> str:
            return "password=OBJECT_PASSWORD_456"

    captured = sanitize_value(
        {
            "text": "Authorization: Bearer BEARER_SECRET_123",
            "url": "https://alice:URL_PASSWORD_123@example.test/path?api_key=URL_TOKEN_456",
            "exception": ValueError("password=EXCEPTION_PASSWORD_123"),
            "object": UnsafeRepresentation(),
        }
    )

    serialized = json.dumps(captured)
    for secret in (
        "BEARER_SECRET_123",
        "URL_PASSWORD_123",
        "URL_TOKEN_456",
        "EXCEPTION_PASSWORD_123",
        "OBJECT_PASSWORD_456",
    ):
        assert secret not in serialized


def test_credentials_in_quoted_json_strings_are_fully_redacted() -> None:
    value = (
        '{"password": "value with spaces and \\"quoted\\" text", "accessToken": "JSON_TOKEN_983"}'
    )

    captured = sanitize_value(value)

    assert isinstance(captured, str)
    assert "value with spaces" not in captured
    assert "quoted" not in captured
    assert "JSON_TOKEN_983" not in captured
    assert captured.count(REDACTED) == 2
    assert sanitize_value(captured) == captured


@pytest.mark.parametrize("scheme", ["Basic", "Bearer", "Token"])
def test_authorization_header_schemes_withhold_the_entire_credential(scheme: str) -> None:
    captured = sanitize_value(f"Authorization: {scheme} HEADER_CREDENTIAL_815")

    assert isinstance(captured, str)
    assert "HEADER_CREDENTIAL_815" not in captured
    assert sanitize_value(captured) == captured


def test_cookie_and_digest_header_lines_do_not_leak_later_fields() -> None:
    headers = (
        "Cookie: user=alice; session=COOKIE_SECRET_815\n"
        'Authorization: Digest username="alice", response="DIGEST_SECRET_815"\n'
        "Accept: application/json"
    )

    captured = sanitize_value(headers)

    assert isinstance(captured, str)
    assert "COOKIE_SECRET_815" not in captured
    assert "DIGEST_SECRET_815" not in captured
    assert "Accept: application/json" in captured
    assert sanitize_value(captured) == captured


@pytest.mark.parametrize("quote", ['"', "'"])
def test_unterminated_quoted_credential_is_withheld(quote: str) -> None:
    captured = sanitize_value(f"password={quote}UNFINISHED_SECRET with spaces\\")

    assert isinstance(captured, str)
    assert "UNFINISHED_SECRET" not in captured
    assert sanitize_value(captured) == captured


@pytest.mark.parametrize(
    ("text", "secret", "kept"),
    [
        ("DB_PASSWORD=PREFIXED_SECRET_1 next", "PREFIXED_SECRET_1", "DB_PASSWORD="),
        ("export GITHUB_TOKEN=PREFIXED_SECRET_2", "PREFIXED_SECRET_2", "GITHUB_TOKEN="),
        ("AWS_SECRET_ACCESS_KEY=PREFIXED_SECRET_3", "PREFIXED_SECRET_3", "AWS_SECRET_ACCESS_KEY="),
        ("app-api-key: PREFIXED_SECRET_4", "PREFIXED_SECRET_4", "app-api-key:"),
        ("__PASSWORD=PREFIXED_SECRET_5", "PREFIXED_SECRET_5", "__PASSWORD="),
    ],
)
def test_prefixed_credential_assignment_is_withheld(text: str, secret: str, kept: str) -> None:
    captured = sanitize_value(text)

    assert isinstance(captured, str)
    assert secret not in captured
    assert kept in captured
    assert sanitize_value(captured) == captured


def test_identifier_containing_credential_word_is_not_an_assignment() -> None:
    assert sanitize_value("tokenizer=fast passwordless=true") == "tokenizer=fast passwordless=true"


def test_failed_container_serialization_never_uses_exception_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenMapping(Mapping[str, object]):
        def __getitem__(self, key: str) -> object:
            raise RuntimeError("password=MAPPING_SECRET")

        def __iter__(self) -> Iterator[str]:
            yield "password"
            raise RuntimeError("password=MAPPING_SECRET")

        def __len__(self) -> int:
            return 1

    @dataclasses.dataclass
    class BrokenDataclass:
        password: str

        def __getattribute__(self, name: str) -> object:
            if name == "password":
                raise RuntimeError("password=DATACLASS_SECRET")
            return super().__getattribute__(name)

    with caplog.at_level(logging.WARNING, logger="agxai.policy.defaults"):
        captured = sanitize_value([BrokenMapping(), BrokenDataclass("DATACLASS_SECRET")])

    assert captured == [
        {"[unserializable mapping]": REDACTED},
        "<unserializable: BrokenDataclass>",
    ]
    assert "MAPPING_SECRET" not in caplog.text
    assert "DATACLASS_SECRET" not in caplog.text


def test_redacting_credentials_in_free_text_is_idempotent() -> None:
    captured = sanitize_value("Authorization: Bearer TOKEN_ABC_123")

    assert sanitize_value(captured) == captured


def test_pii_and_custom_patterns_are_configurable() -> None:
    redactor = Redactor(redact_emails=True, redact_phone_numbers=True, patterns=(r"CUST-\d+",))
    captured = redactor.value("Contact ana@example.test on +1 415 555 1234; customer CUST-839201")

    assert isinstance(captured, str)
    assert "ana@example.test" not in captured
    assert "415 555 1234" not in captured
    assert "CUST-839201" not in captured


json_like = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats()
    | st.text(max_size=10)
    | st.binary(max_size=8)
    | st.datetimes(timezones=st.just(UTC))
    | st.uuids()
    | st.decimals(allow_nan=False),
    lambda children: (
        st.lists(children, max_size=4)
        | st.tuples(children, children)
        | st.frozensets(st.text(max_size=5), max_size=3)
        | st.dictionaries(st.text(max_size=12), children, max_size=4)
    ),
    max_leaves=20,
)


@given(json_like)
def test_sanitized_values_are_always_strict_json(value: object) -> None:
    json.dumps(sanitize_value(value), allow_nan=False)


@given(json_like)
def test_sanitizing_is_idempotent(value: object) -> None:
    once = sanitize_value(value)

    assert sanitize_value(once) == once


secret_names = st.sampled_from(["password", "api_key", "Authorization", "accessToken", "x-api-key"])


@given(
    path=st.lists(st.text(alphabet="abcdefgh", min_size=1, max_size=6), max_size=4),
    name=secret_names,
    secret=st.text(alphabet="0123456789ABCDEF", min_size=12, max_size=20),
)
def test_credentials_never_survive_at_any_depth(path: list[str], name: str, secret: str) -> None:
    value: object = {name: secret}
    for key in reversed(path):
        value = cast("object", {key: [value]})

    assert secret not in json.dumps(sanitize_value(value))


async def test_default_capture_policy_allows_events() -> None:
    event = ExecutionStartedEvent(context=context(), sequence=0)

    decision = await DefaultCapturePolicy().evaluate(event)

    assert decision.allowed
    assert decision.action is PolicyAction.CAPTURE
    assert decision.context == event.context


async def test_default_exposure_policy_withholds_raw_and_private_fields() -> None:
    explanation_context = ExplanationContext(execution=execution(), audience="end_user")

    exposure = await DefaultPolicyProvider().evaluate(explanation_context)

    assert exposure.allowed
    assert exposure.action is PolicyAction.EXPOSE
    assert exposure.audience == "end_user"
    assert exposure.denied_fields == {"private_memory", "raw_content", "content_reference"}


credential_names = st.sampled_from(
    [
        "password",
        "api_key",
        "access_token",
        "client_secret",
        "private_key",
        "authorization",
        "token",
        "secret",
        "cookie",
        "dsn",
        "jwt",
        "credentials",
    ]
)
lowercase = "abcdefghijklmnopqrstuvwxyz"


def camel_case(key: str) -> str:
    head, *rest = key.split("_")
    return head + "".join(part.capitalize() for part in rest)


@given(
    name=credential_names,
    prefix=st.text(alphabet=lowercase + "0123456789", max_size=6),
    path=st.lists(st.sampled_from(["headers", "env", "config"]), max_size=2),
)
def test_credential_names_match_in_every_spelling(name: str, prefix: str, path: list[str]) -> None:
    key = f"{prefix}_{name}" if prefix else name
    spellings = (key, key.upper(), key.replace("_", "-"), key.replace("_", " "), camel_case(key))

    for spelling in spellings:
        assert is_sensitive_key(".".join([*path, spelling]))


@given(st.text(alphabet=lowercase + "_- ", max_size=24))
def test_case_and_separators_never_change_the_verdict(key: str) -> None:
    verdict = is_sensitive_key(key)

    assert is_sensitive_key(key.upper()) is verdict
    assert is_sensitive_key(key.replace("-", "_")) is verdict
    assert is_sensitive_key(key.replace(" ", "-")) is verdict


segments = st.text(alphabet=lowercase + "ABCDEFGHIJ0123456789_- ", max_size=16)


@given(first=segments, second=segments)
def test_dotted_keys_are_sensitive_when_any_segment_is(first: str, second: str) -> None:
    assert is_sensitive_key(f"{first}.{second}") is (
        is_sensitive_key(first) or is_sensitive_key(second)
    )


class _Member(BaseModel):
    child: "_Member | None" = None
    items: list[object] = []
    pair: tuple[str, ...] = ()
    tags: frozenset[str] = frozenset()


def test_unsupported_mapping_keys_are_replaced_by_a_type_marker() -> None:
    cleaned = sanitize_mapping({("password=TUPLE_KEY_SECRET",): "value"})

    assert cleaned == {"<unsupported key: tuple>": "value"}


def test_model_sanitization_preserves_tuple_and_frozenset_members() -> None:
    model = _Member(pair=("token=PAIR_SECRET_VALUE", "safe"), tags=frozenset({"safe"}))

    cleaned = sanitize_model(model)

    assert isinstance(cleaned.pair, tuple)
    assert isinstance(cleaned.tags, frozenset)
    assert cleaned.tags == frozenset({"safe"})
    assert "PAIR_SECRET_VALUE" not in cleaned.model_dump_json()
    assert model.pair[0] == "token=PAIR_SECRET_VALUE"


def test_model_sanitization_rejects_self_referencing_models_without_leaking() -> None:
    model = _Member(items=["password=CYCLE_SECRET"])
    model.child = model

    with pytest.raises(ValueError, match="failed validation or sanitization") as error:
        sanitize_model(model)

    assert "CYCLE_SECRET" not in str(error.value)


def test_model_sanitization_rejects_self_referencing_member_collections() -> None:
    items: list[object] = []
    items.append(items)

    with pytest.raises(ValueError, match="failed validation or sanitization"):
        sanitize_model(_Member.model_construct(items=items))


def test_model_sanitization_rejects_excessively_nested_members() -> None:
    nested: list[object] = []
    current = nested
    for _ in range(40):
        inner: list[object] = []
        current.append(inner)
        current = inner

    with pytest.raises(ValueError, match="failed validation or sanitization"):
        sanitize_model(_Member(items=nested))


# Credential names must be recognized the same way as keys, nested keys, list members,
# and text assignments; each case uses its own secret so a leak is attributable.
@pytest.mark.parametrize(
    ("payload", "secret"),
    [
        ({"AWS_SECRET_ACCESS_KEY": "AWS-SECRET-0001"}, "AWS-SECRET-0001"),
        ({"GITHUB_PAT": "GH-PAT-0002"}, "GH-PAT-0002"),
        ({"nested": {"AWS_SECRET_ACCESS_KEY": "NESTED-AWS-0003"}}, "NESTED-AWS-0003"),
        ({"items": [{"GITHUB_PAT": "LISTED-PAT-0004"}]}, "LISTED-PAT-0004"),
        ({"aws_secret_access_key": "LOWER-AWS-0005"}, "LOWER-AWS-0005"),
        ({"Aws-Secret-Access-Key": "HYPHEN-AWS-0006"}, "HYPHEN-AWS-0006"),
        ({"awsSecretAccessKey": "CAMEL-AWS-0007"}, "CAMEL-AWS-0007"),
        ({"PROD_AWS_SECRET_ACCESS_KEY": "PREFIX-AWS-0008"}, "PREFIX-AWS-0008"),
        ({"github-pat": "HYPHEN-PAT-0009"}, "HYPHEN-PAT-0009"),
        ({"personal_access_token": "PAT-LONG-0010"}, "PAT-LONG-0010"),
        ({"headers.secret_access_key": "DOTTED-AWS-0011"}, "DOTTED-AWS-0011"),
    ],
)
def test_credential_mapping_keys_never_keep_their_values(payload: dict, secret: str) -> None:
    before = json.dumps(payload)

    sanitized = sanitize_value(payload)

    assert secret not in json.dumps(sanitized)
    assert REDACTED in json.dumps(sanitized)
    assert json.dumps(payload) == before


@pytest.mark.parametrize(
    "key",
    [
        "AWS_SECRET_ACCESS_KEY",
        "aws-secret-access-key",
        "secretAccessKey",
        "GITHUB_PAT",
        "github_pat",
        "CI_GITHUB_PAT",
        "GitHubPat",
        "GitHub-PAT",
        "personal-access-token",
    ],
)
def test_cloud_and_forge_credential_names_are_sensitive(key: str) -> None:
    assert is_sensitive_key(key)


@pytest.mark.parametrize(
    "key",
    ["monkey", "keyboard", "primary_key", "sort_key", "key", "api_key_id", "patch", "pattern"],
)
def test_key_like_business_fields_are_not_sensitive(key: str) -> None:
    assert not is_sensitive_key(key)
    assert sanitize_value({key: "visible-value"}) == {key: "visible-value"}


def test_credential_assignments_in_free_text_match_the_key_rules() -> None:
    text = (
        "deploy failed: AWS_SECRET_ACCESS_KEY=TEXT-AWS-0101 "
        "github-pat: TEXT-PAT-0102 personal_access_token=TEXT-PAT-0103 keyboard=qwerty"
    )

    sanitized = sanitize_value(text)

    assert isinstance(sanitized, str)
    for secret in ("TEXT-AWS-0101", "TEXT-PAT-0102", "TEXT-PAT-0103"):
        assert secret not in sanitized
    assert "keyboard=qwerty" in sanitized


def test_direct_redactor_handles_cloud_credentials_in_every_shape() -> None:
    redactor = Redactor()
    payload = {
        "config": {"AWS_SECRET_ACCESS_KEY": "REDACTOR-AWS-0201"},
        "list": [{"GITHUB_PAT": "REDACTOR-PAT-0202"}],
        "log": "GITHUB_PAT=REDACTOR-PAT-0203",
    }

    for result in (redactor.value(payload), redactor.mapping(payload)):
        dumped = json.dumps(result)
        assert "REDACTOR-AWS-0201" not in dumped
        assert "REDACTOR-PAT-0202" not in dumped
        assert "REDACTOR-PAT-0203" not in dumped
    assert payload["config"]["AWS_SECRET_ACCESS_KEY"] == "REDACTOR-AWS-0201"
