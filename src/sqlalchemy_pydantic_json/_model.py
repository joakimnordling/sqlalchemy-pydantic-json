"""
Pydantic models stored in SQLAlchemy JSON columns, with full change tracking.

Usage:

    class Address(EmbeddedPydanticModel):
        city: str = "Helsinki"

    class Settings(EmbeddedPydanticModel):
        tags: set[str] = set()
        address: Address = Address()

    class User(Base):
        ...
        settings: Mapped[Settings] = mapped_column(Settings.column(), default=Settings)
        extra: Mapped[Settings | None] = mapped_column(Settings.column())

Any change anywhere inside `user.settings` (attributes, list/dict/set
mutations, nested models) marks `user` dirty. Use EmbeddedPydanticModel as the base
for the column's model *and* for all of its submodels.
"""

# The type-ignore comments on overrides here are for mypy only: some of the standard library's
# containers don't match their base classes, which mypy checks overrides against (typeshed and
# SQLAlchemy ignore it the same way). pyright has no per-line way to accept them:
# pyright: reportUnnecessaryTypeIgnoreComment=false

from __future__ import annotations

import functools
import operator
import weakref
from abc import ABC, abstractmethod
from collections import Counter, OrderedDict, defaultdict, deque
from collections.abc import Callable, Hashable, Iterable, Iterator
from itertools import compress, count, repeat
from typing import (
    Any,
    Generic,
    Protocol,
    Self,
    SupportsIndex,
    TypeAlias,
    TypeVar,
    cast,
    overload,
)

from pydantic import AliasChoices, AliasPath, BaseModel, PrivateAttr, RootModel
from pydantic.fields import FieldInfo
from sqlalchemy import JSON, Dialect, type_coerce
from sqlalchemy.ext.mutable import Mutable, MutableDict, MutableList, MutableSet
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.types import TypeDecorator, TypeEngine

__all__ = ["EmbeddedPydanticModel", "EmbeddedPydanticRootModel", "PydanticJSON"]

_M = TypeVar("_M", bound=BaseModel)
_T = TypeVar("_T")
_KT = TypeVar("_KT", bound=Hashable)
_VT = TypeVar("_VT")
_RootT = TypeVar("_RootT")


# --------------------------------------------------------------------------
# Column type
# --------------------------------------------------------------------------
class PydanticJSON(TypeDecorator[_M]):
    """
    JSON column type converting to/from a Pydantic model.

    Don't use it directly; use ``Model.column()``, which also enables change
    tracking (a bare PydanticJSON column would not notice in-place changes).
    """

    impl: TypeEngine[Any] | type[TypeEngine[Any]] = JSON
    cache_ok = True

    def __init__(self, model: type[_M], json_type: type[JSON] | JSON = JSON) -> None:
        # Replaces TypeDecorator.__init__, which would build `impl` from the class attribute.
        self.model = model
        self.json_type = json_type(none_as_null=True) if isinstance(json_type, type) else json_type
        self.impl = self.json_type

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        # Computed fields are derived again on load; stored, they'd fail models with extra="forbid".
        return _validate(self.model, value).model_dump(
            mode="json", by_alias=True, exclude_computed_fields=True
        )

    def process_result_value(self, value: Any, dialect: Dialect) -> _M | None:
        # Not strict: a datetime, UUID, set... is stored as a string or a list, which strict mode
        # only accepts from JSON text (as in model_validate_json()).
        return None if value is None else _validate(self.model, value, strict=False)

    def _comparator_factory(self) -> Any:
        # Built from the JSON type's comparator, not TypeDecorator's (super().comparator_factory),
        # which isn't always a class (SQLAlchemy 2.1.2+).
        return _comparator_class(cast("type", self.impl_instance.comparator_factory))

    # A property, as in TypeDecorator (memoized there since SQLAlchemy 2.1.2; here the class is
    # cached by _comparator_class()). Written like this, mypy accepts the override (pyright and ty
    # not: TypeEngine declares a plain, writable attribute).
    comparator_factory = property(_comparator_factory)  # pyright: ignore[reportAssignmentType]  # ty: ignore[incompatible-property-override]

    def coerce_compared_value(self, op: Any, value: Any) -> TypeEngine[Any]:
        # A model, or a whole document compared with == or !=, is stored as the model would be.
        # Anything else is part of a document: JSONB's `contains({"theme": "dark"})`, a key...
        if isinstance(value, self.model) or op in (operator.eq, operator.ne):
            return self
        return self.json_type.coerce_compared_value(op, value)


class _Comparator(TypeDecorator.Comparator[Any]):
    """
    Operators of a PydanticJSON column.

    A value inside the JSON isn't the column's model, so indexing into it
    (``User.settings["theme"]``) gives a plain JSON expression, as for a JSON column.
    """

    __slots__ = ()

    def __getitem__(self, index: Any) -> Any:
        # Not self.type: after unpickling, it can be the NullType of a half-unpickled expression.
        json_type = cast("PydanticJSON[Any]", self.expr.type).json_type
        return type_coerce(self.expr, json_type)[index]

    def __reduce__(self) -> Any:
        # The base class's __reduce__ would rebuild a comparator without this class. The type is
        # passed separately: when this is unpickled, the expression may not be complete yet.
        return _comparator, (self.expr.type, self.expr)


@functools.cache
def _comparator_class(json_comparator: type) -> type[_Comparator]:
    """The comparator class of a PydanticJSON column whose JSON type has `json_comparator`."""
    # _Comparator brings the TypeDecorator operators, json_comparator the JSON type's (has_key...).
    return type("PydanticJSONComparator", (_Comparator, json_comparator), {})


def _comparator(type_: PydanticJSON[Any], expr: Any) -> _Comparator:
    return cast("_Comparator", type_.comparator_factory(expr))


# The JSON is stored with the models' aliases (like Pydantic's own `by_alias=True`). Loading also
# accepts field names, e.g. in rows stored before an alias was added.
def _validate(model: type[_M], value: Any, *, strict: bool | None = None) -> _M:
    return model.model_validate(value, strict=strict, by_alias=True, by_name=True)


# Marks a model_post_init that sets up the tracking. Pydantic wraps model_post_init in every
# subclass (because of the private attribute) with functools.wraps, which copies the mark along.
_LINKS_FIELDS = "_sqlalchemy_pydantic_json_links_fields"
_F = TypeVar("_F", bound=Callable[..., Any])


def _marked_as_linking(post_init: _F) -> _F:
    setattr(post_init, _LINKS_FIELDS, True)
    return post_init


def _links_fields(post_init: object) -> bool:
    """Whether `post_init`, or a function it wraps (functools.wraps), sets up the tracking."""
    while post_init is not None:
        if getattr(post_init, _LINKS_FIELDS, False):
            return True
        post_init = getattr(post_init, "__wrapped__", None)
    return False


def _linking_post_init(
    post_init: Callable[[EmbeddedPydanticModel, Any], None],
) -> Callable[[EmbeddedPydanticModel, Any], None]:
    @functools.wraps(post_init)
    def model_post_init(self: EmbeddedPydanticModel, context: Any, /) -> None:
        post_init(self, context)
        self._link_fields()  # linking again (if it also called super()) is harmless

    return _marked_as_linking(model_post_init)


def _check_aliases_round_trip(model: type[BaseModel]) -> None:
    """Raise if a field is stored under a name it can't be loaded from again."""
    for name, field in model.model_fields.items():
        stored = field.serialization_alias or name
        if stored not in _loadable_names(name, field):
            raise TypeError(
                f"{model.__name__}.{name} is stored as {stored!r} (its serialization alias), "
                f"but can't be loaded from that name (validation alias: "
                f"{field.validation_alias!r}). Use the same alias for both, or include "
                f"{stored!r} in the validation alias with AliasChoices."
            )


def _loadable_names(name: str, field: FieldInfo) -> set[str]:
    names = {name}
    aliases = field.validation_alias
    choices = aliases.choices if isinstance(aliases, AliasChoices) else [aliases]
    for choice in choices:
        if isinstance(choice, str):
            names.add(choice)
        elif isinstance(choice, AliasPath) and len(choice.path) == 1:
            names.add(str(choice.path[0]))
    return names


# --------------------------------------------------------------------------
# Parent links (supports several parents; stale links are pruned lazily)
# --------------------------------------------------------------------------
class _Parent(Protocol):
    """A model or container that can hold tracked values."""

    def _notify(self) -> None: ...


_P = TypeVar("_P", bound=_Parent)
_H = TypeVar("_H")


class _Link(ABC, Generic[_P, _H]):
    """
    A weak link from a child to a parent, with a hint of where the parent holds the child.

    Checking the hint is a single lookup. When the child has moved (after an insert, a sort,
    ...), the parent is searched instead, and the hint is updated.

    A tuple can't be a parent: it never changes, and can't hold links. The items inside a tuple
    are linked to the tuple's parent instead, and `path` holds their indexes in the tuple (and in
    the tuples inside it).
    """

    __slots__ = ("hint", "parent", "path")
    parent: weakref.ref[_P]
    hint: _H
    path: tuple[int, ...]

    def __init__(self, parent: _P, hint: _H, path: tuple[int, ...] = ()) -> None:
        self.parent = weakref.ref(parent)
        self.hint = hint
        self.path = path

    def notify(self, child: object) -> bool:
        """Notify the parent if it still holds `child`; False if it doesn't (or is gone)."""
        parent = self.parent()
        if parent is None:
            return False
        held = _in_tuples(self._at_hint(parent), self.path) is child
        if not (held or self._find_and_update_hint(parent, child)):
            return False
        parent._notify()
        return True

    # None if there's no such value: never the child, which is always a model or container
    @abstractmethod
    def _at_hint(self, parent: _P) -> object: ...

    @abstractmethod
    def _find_and_update_hint(self, parent: _P, child: object) -> bool: ...

    def _find_in(self, values: Iterable[tuple[_H, object]], child: object) -> bool:
        """Point the hint at `child` among the (hint, value) pairs, or inside a tuple there."""
        for hint, value in values:
            path = _path_to(child, value)
            if path is not None:
                self.hint, self.path = hint, path
                return True
        return False


def _in_tuples(value: object, path: tuple[int, ...]) -> object:
    """The item at `path` in `value` and the tuples inside it (`value` itself if empty), or None."""
    for i in path:
        if not isinstance(value, tuple) or i >= len(cast("tuple[object, ...]", value)):
            return None
        value = cast("tuple[object, ...]", value)[i]
    return value


def _path_to(child: object, value: object) -> tuple[int, ...] | None:
    """Where `child` is in `value`: () for `value` itself, or its path in tuples; else None."""
    if value is child:
        return ()
    if isinstance(value, tuple):
        for i, item in enumerate(cast("tuple[object, ...]", value)):
            path = _path_to(child, item)
            if path is not None:
                return (i, *path)
    return None


_NEAR = 8  # how far an insert or delete near an item usually moves it


class _IndexLink(_Link["_TrackedSequence", int]):
    """A list or deque holds the child, at an index."""

    __slots__ = ()

    def _at_hint(self, parent: _TrackedSequence) -> object:
        return parent[self.hint] if self.hint < len(parent) else None

    def _find_and_update_hint(self, parent: _TrackedSequence, child: object) -> bool:
        return (
            self._find_in(self._near_hint(parent), child)
            or self._find_directly(parent, child)
            or self._find_in(enumerate(parent), child)  # inside a tuple, or not there at all
        )

    def _near_hint(self, parent: _TrackedSequence) -> Iterator[tuple[int, object]]:
        """The items around the old index: an insert or delete near the child moves it a little."""
        for i in range(max(self.hint - _NEAR, 0), min(self.hint + _NEAR + 1, len(parent))):
            yield i, parent[i]

    def _find_directly(self, parent: _TrackedSequence, child: object) -> bool:
        """Quickly find `child` itself (not inside a tuple) anywhere in the list or deque."""
        index = _index_of(parent, child)
        if index is None:
            return False
        self.hint, self.path = index, ()
        return True


def _index_of(items: Iterable[Any], value: object) -> int | None:
    """The index of `value` in `items`, compared with `is` (list.index() would use ==), or None."""
    # the same as `next((i for i, item in enumerate(items) if item is value), None)`, looping in C
    return next(compress(count(), map(operator.is_, items, repeat(value))), None)


class _KeyLink(_Link["_TrackedMapping", Hashable]):
    """A dict holds the child, under a key."""

    __slots__ = ()

    def _at_hint(self, parent: _TrackedMapping) -> object:
        return parent.get(self.hint)

    def _find_and_update_hint(self, parent: _TrackedMapping, child: object) -> bool:
        return self._find_in(parent.items(), child)


class _FieldLink(_Link["EmbeddedPydanticModel", str]):
    """A model holds the child, in a field or an extra value (extra="allow")."""

    __slots__ = ()

    def _at_hint(self, parent: EmbeddedPydanticModel) -> object:
        value = vars(parent).get(self.hint)
        extra = parent.__pydantic_extra__
        return extra.get(self.hint) if value is None and extra else value

    def _find_and_update_hint(self, parent: EmbeddedPydanticModel, child: object) -> bool:
        values = ((name, values[name]) for values, name in _model_values(parent))
        return self._find_in(values, child)


class _ParentLinks:
    """The links to every parent of a model or container; stale links are dropped lazily."""

    __slots__ = ("_refs",)

    def __init__(self) -> None:
        self._refs: dict[int, _Link[Any, Any]] = {}

    def add(self, link: _Link[Any, Any]) -> None:
        self._refs[id(link.parent())] = link

    def notify(self, child: object) -> None:
        for key, link in list(self._refs.items()):
            # a parent that was garbage collected, or no longer holds the
            # child (popped, replaced, ...), is dropped instead of notified
            if not link.notify(child):
                self._refs.pop(key, None)

    # Links aren't part of a model's value; Pydantic's `==` compares private attributes too, so
    # without this no two models would ever be equal.
    def __eq__(self, other: object) -> bool:
        return isinstance(other, _ParentLinks) or NotImplemented

    __hash__ = None  # type: ignore[assignment]

    # copies (copy.copy and copy.deepcopy use this too) and pickles start out unlinked
    def __reduce__(self) -> tuple[type[_ParentLinks], tuple[()]]:
        return (_ParentLinks, ())


def _model_values(model: EmbeddedPydanticModel) -> Iterator[tuple[dict[str, Any], str]]:
    """Where `model` keeps each of its values: its fields, and its extra values (extra="allow")."""
    d = vars(model)
    for name in type(model).model_fields:
        if name in d:  # missing after `del model.field`
            yield d, name
    extra = model.__pydantic_extra__
    if extra:
        for name in extra:
            yield extra, name


_SCALARS = frozenset({str, int, float, bool, type(None)})


def _link(
    value: Any, link_type: type[_Link[_P, _H]], parent: _P, hint: _H, path: tuple[int, ...] = ()
) -> Any:
    """Return `value` with tracking enabled, linked to `parent`, which holds it at `hint`."""
    if type(value) in _SCALARS:  # the most common values: nothing to track
        return value
    # the link is only created for a value that is linked
    tracked: _Tracked
    if isinstance(value, EmbeddedPydanticModel):
        # add, not replace: the same instance may live in several places
        value._links.add(link_type(parent, hint, path))
        return value
    if isinstance(value, tuple):  # not a parent: its items are linked to the tuple's parent
        items = cast("tuple[Any, ...]", value)
        linked = [_link(item, link_type, parent, hint, (*path, i)) for i, item in enumerate(items)]
        return items if all(map(operator.is_, linked, items)) else _rebuilt(items, linked)
    if isinstance(value, _TrackedContainer):
        tracked = cast("_Tracked", value)
    elif isinstance(value, list):
        # a new container has no parents yet, so filling it (which links each item to it)
        # notifies nobody
        tracked = _TrackedList(cast("list[Any]", value))
    elif isinstance(value, defaultdict):
        with_default = cast("defaultdict[Any, Any]", value)
        tracked = _TrackedDefaultDict(with_default.default_factory, with_default)
    elif isinstance(value, Counter):
        tracked = _TrackedCounter(cast("Counter[Any]", value))
    elif isinstance(value, OrderedDict):
        tracked = _TrackedOrderedDict(cast("OrderedDict[Any, Any]", value))
    elif isinstance(value, dict):
        tracked = _TrackedDict()
        tracked.update(cast("dict[Any, Any]", value))
    elif isinstance(value, set):  # set items are hashable, so never models/lists/dicts
        tracked = _TrackedSet(cast("set[Any]", value))
    elif isinstance(value, deque):
        queue = cast("deque[Any]", value)
        tracked = _TrackedDeque(queue, queue.maxlen)
    else:
        return value
    tracked._links.add(link_type(parent, hint, path))
    return tracked


def _rebuilt(original: tuple[Any, ...], items: list[Any]) -> tuple[Any, ...]:
    """A tuple of the same type as `original` (e.g. a named tuple), holding `items`."""
    make_named_tuple = getattr(original, "_make", None)
    return make_named_tuple(items) if make_named_tuple else type(original)(items)


def _own_containers(value: Any) -> Any:
    """For a shallow copy: `value`, with its containers copied (also those inside tuples)."""
    if isinstance(value, list | dict | set | deque):
        return cast("list[Any] | dict[Any, Any] | set[Any] | deque[Any]", value).copy()
    if isinstance(value, tuple):
        items = cast("tuple[Any, ...]", value)
        return _rebuilt(items, [_own_containers(item) for item in items])
    return value


# --------------------------------------------------------------------------
# Tracked containers (SQLAlchemy's Mutable* already hook every mutating method)
# --------------------------------------------------------------------------
class _TrackedContainer:
    @property
    def _links(self) -> _ParentLinks:
        try:
            links: _ParentLinks = self.__dict__["_links_"]
        except KeyError:
            links = self.__dict__["_links_"] = _ParentLinks()
        return links

    def changed(self) -> None:
        self._links.notify(self)

    def _notify(self) -> None:  # a child inside this container changed
        self.changed()


# MutableList's and MutableSet's in-place operators (__iadd__, __ior__, ...) don't match list's and
# set's; that comes from SQLAlchemy.
class _TrackedList(_TrackedContainer, MutableList[_T]):  # ty: ignore[incompatible-method-override]
    # MutableList pickles and deep-copies itself as `cls(items)`: link the items here too.
    def __init__(self, items: Iterable[_T] = (), /) -> None:
        super().__init__()
        self.extend(items)

    def __setitem__(self, index: SupportsIndex | slice, value: _T | Iterable[_T]) -> None:
        if isinstance(index, slice):
            start, stop, step = index.indices(len(self))
            positions = count(start) if step == 1 else range(start, stop, step)
            items = cast("Iterable[_T]", value)
            # not strict: count() never ends; list raises for an extended slice of the wrong size
            value = [_link(x, _IndexLink, self, p) for p, x in zip(positions, items, strict=False)]
        else:
            i = operator.index(index)
            value = _link(value, _IndexLink, self, i + len(self) if i < 0 else i)
        super().__setitem__(index, value)

    def append(self, x: _T) -> None:
        super().append(_link(x, _IndexLink, self, len(self)))

    def extend(self, x: Iterable[_T]) -> None:
        start = len(self)
        super().extend([_link(v, _IndexLink, self, start + i) for i, v in enumerate(x)])

    def insert(self, i: SupportsIndex, x: _T) -> None:
        n, index = len(self), operator.index(i)
        position = max(index + n, 0) if index < 0 else min(index, n)  # as list.insert clamps it
        super().insert(i, _link(x, _IndexLink, self, position))

    # sort() and reverse() move items without __setitem__: update every item's position
    def sort(self, **kw: Any) -> None:
        super().sort(**kw)
        _update_positions(self)

    def reverse(self) -> None:
        super().reverse()
        _update_positions(self)


def _update_positions(sequence: _TrackedSequence) -> None:
    for i, item in enumerate(sequence):
        _link(item, _IndexLink, sequence, i)  # already tracked: only updates the links


class _TrackedDict(_TrackedContainer, MutableDict[_KT, _VT]):
    def __setitem__(self, key: _KT, value: _VT) -> None:
        super().__setitem__(key, _link(value, _KeyLink, self, key))

    # same overloads as MutableDict.setdefault
    @overload
    def setdefault(
        self: _TrackedDict[_KT, _T | None], key: _KT, value: None = None
    ) -> _T | None: ...

    @overload
    def setdefault(self, key: _KT, value: _VT) -> _VT: ...

    def setdefault(self, key: _KT, value: object = None) -> object:
        return super().setdefault(key, _link(value, _KeyLink, self, key))

    def update(self, *a: Any, **kw: _VT) -> None:
        super().update({k: _link(v, _KeyLink, self, k) for k, v in dict(*a, **kw).items()})

    # dict's own |= skips update() (MutableDict only has one of its own from SQLAlchemy 2.1.4)
    def __ior__(self, other: Any) -> Self:  # type: ignore[override, misc]
        self.update(other)
        return self


# MutableDict.pop() doesn't declare all of dict.pop()'s overloads; that comes from SQLAlchemy.
class _TrackedDefaultDict(  # pyright: ignore[reportIncompatibleMethodOverride]
    _TrackedDict[_KT, _VT], defaultdict[_KT, _VT]
):
    # defaultdict.copy() creates the copy as `cls(default_factory, items)`: link the items here too.
    def __init__(
        self, default_factory: Callable[[], _VT] | None = None, items: Any = (), /
    ) -> None:
        super().__init__(default_factory)
        self.update(items)

    def __missing__(self, key: _KT) -> _VT:
        # defaultdict's own returns the new default as it was, not the tracked value that's stored
        if self.default_factory is None:
            raise KeyError(key)
        self[key] = self.default_factory()
        return self[key]


class _TrackedSet(_TrackedContainer, MutableSet[_T]):  # ty: ignore[incompatible-method-override]
    pass


class _TrackedOrderedDict(_TrackedContainer, OrderedDict[_KT, _VT]):
    """
    An OrderedDict that tracks changes.

    Not a MutableDict: it changes the dict with dict's own methods, which would skip the
    OrderedDict's bookkeeping of the order. update(), setdefault(), |= and copy() go through
    __setitem__; the other methods that change it are hooked here.
    """

    # OrderedDict.copy() creates the copy as `cls(items)`
    def __init__(self, items: Any = (), /) -> None:
        super().__init__()
        self.update(items)

    def __setitem__(self, key: _KT, value: _VT) -> None:
        super().__setitem__(key, _link(value, _KeyLink, self, key))
        self.changed()

    def __delitem__(self, key: _KT) -> None:
        super().__delitem__(key)
        self.changed()

    @overload
    def pop(self, key: _KT) -> _VT: ...

    @overload
    def pop(self, key: _KT, default: _VT) -> _VT: ...

    @overload
    def pop(self, key: _KT, default: _T) -> _VT | _T: ...

    def pop(self, key: _KT, *args: Any, **kwargs: Any) -> Any:
        found = key in self
        value = super().pop(key, *args, **kwargs)
        if found:
            self.changed()
        return value

    def popitem(self, last: bool = True) -> tuple[_KT, _VT]:
        item = super().popitem(last)
        self.changed()
        return item

    def clear(self) -> None:
        super().clear()
        self.changed()

    def move_to_end(self, key: _KT, last: bool = True) -> None:
        super().move_to_end(key, last)
        self.changed()


class _TrackedCounter(_TrackedContainer, Counter[_KT]):
    """
    A Counter that tracks changes. Its values are counts, so there's nothing to link.

    Not a MutableDict: its update() would replace the counts instead of adding to them. Most of
    Counter's methods change it with __setitem__ and __delitem__; the others are hooked here.
    """

    def __setitem__(self, key: _KT, value: int) -> None:
        super().__setitem__(key, value)
        self.changed()

    def __delitem__(self, elem: object) -> None:
        found = elem in self  # Counter ignores a missing key
        super().__delitem__(elem)
        if found:
            self.changed()

    # an empty Counter's update() skips __setitem__
    def update(self, *args: Any, **kwargs: int) -> None:
        super().update(*args, **kwargs)
        self.changed()

    @overload
    def pop(self, key: object, /) -> int: ...

    @overload
    def pop(self, key: object, default: int, /) -> int: ...

    @overload
    def pop(self, key: object, default: _T, /) -> int | _T: ...

    def pop(self, key: Any, /, *default: Any) -> Any:
        found = key in self
        value = super().pop(key, *default)
        if found:
            self.changed()
        return value

    def popitem(self) -> tuple[_KT, int]:
        item = super().popitem()
        self.changed()
        return item

    def clear(self) -> None:
        super().clear()
        self.changed()

    def setdefault(self, key: _KT, default: Any = None, /) -> Any:  # as dict's: None by default
        if key not in self:
            self[key] = default
        return self[key]


class _TrackedDeque(_TrackedContainer, deque[_T]):
    """
    A deque that tracks changes. SQLAlchemy has no mutable deque: every method that changes it is
    hooked here.

    An item that only shifts (appendleft(), rotate(), an item dropped at maxlen, ...) keeps its
    old position as a hint: it's found near it, or searched for once.
    """

    # deque.copy(), pickling and deep copies create the deque as `cls(items, maxlen)` or `cls()`
    def __init__(self, items: Iterable[_T] = (), maxlen: int | None = None) -> None:
        super().__init__((), maxlen)
        self.extend(items)

    def __setitem__(self, key: SupportsIndex, value: _T, /) -> None:  # type: ignore[override]
        i = operator.index(key)
        super().__setitem__(key, _link(value, _IndexLink, self, i + len(self) if i < 0 else i))
        self.changed()

    def __delitem__(self, key: SupportsIndex, /) -> None:  # type: ignore[override]
        super().__delitem__(key)
        self.changed()

    def __iadd__(self, value: Iterable[_T], /) -> Self:
        self.extend(value)
        return self

    def __imul__(self, value: SupportsIndex, /) -> Self:
        super().__imul__(operator.index(value))
        self.changed()
        return self

    def append(self, x: _T, /) -> None:
        super().append(_link(x, _IndexLink, self, len(self)))
        self.changed()

    def appendleft(self, x: _T, /) -> None:
        super().appendleft(_link(x, _IndexLink, self, 0))
        self.changed()

    def extend(self, iterable: Iterable[_T], /) -> None:
        start = len(self)
        super().extend([_link(x, _IndexLink, self, start + i) for i, x in enumerate(iterable)])
        self.changed()

    def extendleft(self, iterable: Iterable[_T], /) -> None:
        items = list(iterable)
        last = len(items) - 1  # they're added one by one to the left: in reverse order
        super().extendleft([_link(x, _IndexLink, self, last - i) for i, x in enumerate(items)])
        self.changed()

    def insert(self, i: SupportsIndex, x: _T, /) -> None:
        n, index = len(self), operator.index(i)
        position = max(index + n, 0) if index < 0 else min(index, n)  # as deque.insert clamps it
        super().insert(index, _link(x, _IndexLink, self, position))
        self.changed()

    def pop(self) -> _T:  # type: ignore[override]
        item = super().pop()
        self.changed()
        return item

    def popleft(self) -> _T:
        item = super().popleft()
        self.changed()
        return item

    def remove(self, value: _T, /) -> None:
        super().remove(value)
        self.changed()

    def clear(self) -> None:
        super().clear()
        self.changed()

    def rotate(self, n: SupportsIndex = 1, /) -> None:
        super().rotate(operator.index(n))
        self.changed()

    def reverse(self) -> None:
        super().reverse()
        _update_positions(self)
        self.changed()


# The containers holding their children at an index or under a key, and all of them
_TrackedSequence: TypeAlias = "_TrackedList[Any] | _TrackedDeque[Any]"
_TrackedMapping: TypeAlias = "_TrackedDict[Any, Any] | _TrackedOrderedDict[Any, Any]"
_Tracked: TypeAlias = "_TrackedSequence | _TrackedMapping | _TrackedSet[Any] | _TrackedCounter[Any]"


# --------------------------------------------------------------------------
# The base model
# --------------------------------------------------------------------------
class EmbeddedPydanticModel(Mutable, BaseModel):
    """Base class for models stored in a JSON column, and for their submodels."""

    _links: _ParentLinks = PrivateAttr(default_factory=_ParentLinks)

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        _check_aliases_round_trip(cls)
        # A model_post_init of the subclass's own also sets up tracking, whether or not it calls
        # super().model_post_init().
        own_post_init = cls.__dict__.get("model_post_init")
        if own_post_init is not None and not _links_fields(own_post_init):
            setattr(cls, "model_post_init", _linking_post_init(own_post_init))  # noqa: B010

    @_marked_as_linking
    def model_post_init(self, context: Any, /) -> None:
        self._link_fields()

    def _link_fields(self) -> None:
        for values, name in list(_model_values(self)):
            values[name] = _link(values[name], _FieldLink, self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name in type(self).model_fields:
            values = vars(self)
        elif self.__pydantic_extra__ is not None and name in self.__pydantic_extra__:
            values = self.__pydantic_extra__
        else:  # a private attribute
            return
        values[name] = _link(values[name], _FieldLink, self, name)
        self._notify()

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        self._notify()

    def _notify(self) -> None:
        self.changed()
        self._links.notify(self)

    def changed(self) -> None:
        """
        Flag every ORM row that currently holds this instance as modified.

        Like Mutable.changed(), but skips (and forgets) rows that no longer hold
        this exact instance, e.g. expired after a commit or since reassigned.
        """
        for state, key in list(self._parents.items()):
            obj = state.obj()
            if obj is None or state.dict.get(key) is not self:
                self._parents.pop(state, None)
                continue
            flag_modified(obj, key)

    # --- copies are independent: not linked to the original's parents/rows ---
    def __copy__(self) -> Self:
        new = super().__copy__()
        for values, name in _model_values(new):  # a shallow copy shares containers; give it its own
            values[name] = _own_containers(values[name])
        return new._detached()

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> Self:
        return super().__deepcopy__(memo)._detached()

    def _detached(self) -> Self:
        vars(self).pop("_parents", None)
        self._links = _ParentLinks()
        self._link_fields()
        return self

    def __getstate__(self) -> dict[Any, Any]:
        state = super().__getstate__()
        state["__dict__"] = {k: v for k, v in state["__dict__"].items() if k != "_parents"}
        return state

    def __setstate__(self, state: dict[Any, Any]) -> None:
        super().__setstate__(state)
        self._link_fields()

    # --- SQLAlchemy Mutable hooks ---
    @classmethod
    def coerce(cls, key: str, value: Any) -> Self | None:
        if value is None or isinstance(value, cls):
            return value
        # a RootModel's root can be anything: a list, a submodel, ...
        if isinstance(value, dict) or issubclass(cls, RootModel):
            return _validate(cls, value)
        return cast("Self | None", super().coerce(key, value))

    @classmethod
    def column(cls, json_type: type[JSON] | JSON = JSON) -> PydanticJSON[Self]:
        """
        Column type for ``mapped_column()``, with change tracking enabled.

        `json_type` is the underlying column type: the generic ``JSON`` by default, or e.g.
        PostgreSQL's ``JSONB``. A class is created with ``none_as_null=True``, so that ``None`` is
        stored as SQL ``NULL``. An instance is used as is, e.g. JSONB on PostgreSQL only::

            JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")
        """
        return cast("PydanticJSON[Self]", cls.as_mutable(PydanticJSON(cls, json_type)))


class EmbeddedPydanticRootModel(EmbeddedPydanticModel, RootModel[_RootT], Generic[_RootT]):
    """
    Base class for a column whose value is a list, a union of models, ...: Pydantic's RootModel.

    The list or model itself is the ``root`` attribute, e.g. ``items.root.append(item)``::

        class Items(EmbeddedPydanticRootModel[list[Item]]):
            pass
    """

    # EmbeddedPydanticModel comes first: its copying and pickling must win over RootModel's.
