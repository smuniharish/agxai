"""Read-only JSON values shared by canonical records and request models."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from types import MappingProxyType
from typing import Annotated, Any, NoReturn, Self, final

from pydantic import AfterValidator, JsonValue, PlainSerializer

type FrozenJson = (
    str | int | float | bool | tuple[FrozenJson, ...] | Mapping[str, FrozenJson] | None
)
"""JSON data with read-only containers: objects are read-only mappings, arrays are tuples."""


@final
class FrozenDict(Mapping[str, Any]):
    """A deeply read-only JSON object, shared by records instead of copied.

    Construction copies the input and freezes every value with `freeze`, so no
    reference the caller kept can change it. The entries are held behind a
    ``MappingProxyType`` over a dict that only the constructor ever sees, and
    the instance rejects attribute assignment and deletion, so neither item
    access nor attribute access can change, replace, or remove them. Unlike a
    bare ``MappingProxyType``, a `FrozenDict` can be hashed, compared, pickled,
    and copied; copying returns the instance itself.
    """

    __slots__ = ("_data",)
    _data: MappingProxyType[str, Any]

    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        items: dict[str, Any] = {}
        for key, value in (data or {}).items():
            if not isinstance(key, str):
                raise TypeError(f"JSON object keys must be strings, not {type(key).__name__}")
            items[key] = freeze(value)
        object.__setattr__(self, "_data", MappingProxyType(items))

    def __setattr__(self, name: str, value: object) -> NoReturn:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def __delattr__(self, name: str) -> NoReturn:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __contains__(self, key: object) -> bool:
        return key in self._data

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __hash__(self) -> int:
        return hash(frozenset(self._data.items()))

    def __repr__(self) -> str:
        return repr(dict(self._data))

    def __copy__(self) -> Self:
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        return self

    def __reduce__(self) -> tuple[type[FrozenDict], tuple[dict[str, Any]]]:
        return (FrozenDict, (dict(self._data),))


def freeze(value: object) -> Any:
    """Return a deeply read-only copy of a JSON value.

    Objects become `FrozenDict`, arrays (lists or tuples) become tuples, and
    strings, numbers, booleans, and ``None`` are returned as they are. Any other
    value raises `TypeError`, so a mutable object is never kept.
    """
    if value is None or isinstance(value, str | int | float | FrozenDict):
        return value
    if isinstance(value, Mapping):
        return FrozenDict(value)
    if isinstance(value, list | tuple):
        return tuple(freeze(item) for item in value)
    raise TypeError(f"{type(value).__name__} is not a JSON value")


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
