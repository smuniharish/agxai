"""Read-only JSON values shared by canonical records and request models."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Annotated, Any

from pydantic import AfterValidator, JsonValue, PlainSerializer

type FrozenJson = (
    str | int | float | bool | tuple[FrozenJson, ...] | Mapping[str, FrozenJson] | None
)
"""JSON data with read-only containers: objects are read-only mappings, arrays are tuples."""


class FrozenDict(Mapping[str, Any]):
    """A read-only mapping that, unlike ``MappingProxyType``, can be hashed, copied, and pickled."""

    __slots__ = ("_data",)

    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        self._data = dict(data or {})

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __hash__(self) -> int:
        return hash(frozenset(self._data.items()))

    def __repr__(self) -> str:
        return repr(self._data)

    def __reduce__(self) -> tuple[type[FrozenDict], tuple[dict[str, Any]]]:
        return (FrozenDict, (self._data,))


def freeze(value: Any) -> Any:
    """Return ``value`` with every mapping made read-only and every list a tuple."""
    if isinstance(value, Mapping):
        return FrozenDict({key: freeze(item) for key, item in value.items()})
    if isinstance(value, tuple | list):
        return tuple(freeze(item) for item in value)
    return value


def thaw(value: Any) -> JsonValue:
    """Return plain JSON (dicts and lists) for a `FrozenJson` value."""
    if isinstance(value, Mapping):
        return {key: thaw(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [thaw(item) for item in value]
    return value


FrozenValue = Annotated[FrozenJson, AfterValidator(freeze), PlainSerializer(thaw)]
"""A JSON field held as `FrozenJson` and serialized as plain JSON."""

FrozenMapping = Annotated[Mapping[str, FrozenJson], AfterValidator(freeze), PlainSerializer(thaw)]
"""A JSON object field held as a read-only mapping and serialized as a dict."""
