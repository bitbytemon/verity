"""Type model and C naming rules for the Verity native (C99) backend.

The native backend is the third lowering of a verified module (phase 3B): the
bytecode VM in :mod:`verity.vm` interprets, and :mod:`verity.native.codegen_c` emits
C99 that a host C compiler turns into a self-contained executable.

Only the machine-representable half of Verity crosses the boundary:

=================  ==========================  ==============================
Verity type          C spelling                  notes
=================  ==========================  ==============================
``int``            ``verity_int`` (``int64_t``)   exact 64-bit two's complement
``float``          ``verity_float`` (``double``)  IEEE-754 binary64
``bool``           ``verity_bool`` (``bool``)     one byte, ``true``/``false``
``str``            ``verity_str`` (``char *``)    immutable, arena-allocated
``None``           ``verity_unit``                one inhabitant
``list[T]``        ``verity_list_T``              handle struct, see below
``tuple[T, ...]``  ``verity_tuple_T``             handle struct, read-only
``dict[str, V]``   ``verity_dict_str_V``          handle struct, see below
``Option[T]``      ``verity_Option_T``            tagged union, see below
``Result[T, E]``   ``verity_Result_T_E``          tagged union, see below
a user class       ``verity_<Name>``              handle struct, see below
=================  ==========================  ==============================

Every algebraic data type becomes an ordinary C struct holding a ``verity_tag``
discriminant plus a union of the variant payloads::

    typedef struct verity_Option_int {
        verity_tag tag;                  /* VRT_OPTION_SOME / VRT_OPTION_NOTHING */
        union {
            verity_int some;
        } as;
    } verity_Option_int;

:class:`AdtRegistry` collects those structs (in dependency order, so nested
options typedef correctly) together with the inline constructors, predicates and
accessors the generated code calls.  Accessors trap when the variant does not
match, which is the native counterpart of :class:`verity.errors.VerityRuntimeError`.

``list[T]`` is monomorphised the same way, but the payload is one ``verity_int``
naming a runtime list, so items keep their C type without a tag::

    typedef struct verity_list_int {
        verity_int handle;               /* 1-based index into the list table */
    } verity_list_int;

:class:`ListRegistry` emits that struct plus the inline accessors the lowering
calls (``verity_list_int_new``, ``_len``, ``_get``, ``_set``, ``_push``, ...).
A list holds ``int``, ``float``, ``bool``, ``str`` items, an instance of a class
the unit declares, and any of those containers again: a ``list[list[int]]`` item
is one ``verity_list_int`` handle, the same fixed-size value a list of strings
stores for a string, and a ``list[Point]`` item is the very ``verity_Point`` handle
a ``Point`` variable already is, so a container of instances keeps the aliasing
and the identity ``==`` the VM gives it.  An ``Option`` is *not* an item type --
a union is a tagged struct the accessors do not copy -- so it is refused, and a
container item with no ordering (anything but a scalar) refuses ``sort()``.

``tuple[T, ...]`` is a *separate* handle struct over the same runtime table,
which is what keeps a tuple and a list apart in C: ``verity_tuple_int`` and
``verity_list_int`` do not convert into one another, so a tuple display can never be
used where a mutable list is expected.  :class:`TupleRegistry` emits only the
read side of the list helpers -- ``_new``, ``_len``, ``_get``, ``_push`` (the
lowering pushes the items of a display before the value is bound), ``_slice``,
``_index``, ``_count``, ``_contains``, ``_equal`` and ``_text`` -- because a
tuple has no ``_set``, ``insert``, ``pop``, ``sort`` or ``reverse``.  The
``_text`` helper renders ``repr``: ``(1, 2)``, ``(1,)`` for one item and ``()``
for none, exactly as CPython does.  A native tuple is homogeneous
(``tuple[T, ...]``); ``tuple[str, int]`` has no native spelling, and neither does
a tuple of those (`tuple[tuple[str, int], ...]`), because each of its items would
store two types.  A tuple *of* native containers does lower -- the lexer tables
in ``src/frontend/ast.vty`` are ``tuple[tuple[str, ...], ...]`` -- for the same
reason a list of them does.

``dict[str, V]`` has the same shape, with the key type pinned to ``str``::

    typedef struct verity_dict_str_int {
        verity_int handle;               /* 1-based index into the dict table */
    } verity_dict_str_int;

Its accessors (``verity_dict_str_int_new``, ``_len``, ``_get``, ``_set``, ``_has``,
``_get_or``, ``_pop``, ``_setdefault``, ``_update``, ``_copy``, ``_key_at``,
``_equal``, ``_text``) are emitted by :class:`DictRegistry`, which
:class:`TypeRegistry` owns beside the lists and the unions.  The runtime keeps
entries in insertion order, so a display, a ``for`` loop over the keys and a
``pop`` all report the order Python does.

A user class becomes a *record*: the same handle shape, over a runtime block that
holds the fields of one instance::

    typedef struct verity_Point {            /* the value a program passes around */
        verity_int handle;                   /* 1-based index into the record table */
    } verity_Point;

    typedef struct verity__Point_data {      /* the fields behind one handle */
        unsigned char verity__set_x;
        verity_int x;
        unsigned char verity__set_y;
        verity_int y;
    } verity__Point_data;

:class:`RecordRegistry` emits both structs plus ``verity_Point_new``,
``verity_Point_unset``, ``verity_Point_get_x``/``_set_x`` per field, ``verity_Point_equal``
and ``verity_Point_text`` (the ``<Point object>`` rendering the VM prints).  Each
field carries a "has been assigned" flag, so reading a field that no ``__init__``
(or class-level default) has set traps, exactly where the VM raises
``AttributeError``.  Handle typedefs are emitted before every other type,
because a record may hold a ``list``, a ``dict`` or a union -- and record *data*
structs follow the unions for the same reason.

:class:`TypeRegistry` is the whole type environment of a translation unit: it
declares every list and dict before the first union that mentions one, which is
what ``Option[list[int]]`` needs.

Anything else -- unions, ``Any``, lists or tuples of anything but those item
types, dicts whose key is not ``str`` or whose value is not one of them -- has no
native representation and raises :class:`NativeError`.  A class name is an item
type only when the caller passes the unit's record registry: that is how the
model learns ``Point`` in ``list[Point]`` is a record and not an unknown name.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from ..ast import VerityType
from ..errors import VerityRuntimeError

__all__ = [
    "ADT_MEMBERS",
    "DICT_VALUE_TYPES",
    "LIST_ITEM_TYPES",
    "SCALAR_CTYPES",
    "TUPLE_ITEM_TYPES",
    "AdtRegistry",
    "DictRegistry",
    "ListRegistry",
    "NativeError",
    "RecordField",
    "RecordRegistry",
    "RecordType",
    "TupleRegistry",
    "TypeRegistry",
    "c_name",
    "container_item",
    "ctype",
    "dict_types",
    "is_native_type",
    "item_is_orderable",
    "item_kind",
    "list_element",
    "mangle",
    "native_type",
    "tuple_element",
    "zero_expression",
]

#: C spelling of every primitive Verity type the native backend lowers.
SCALAR_CTYPES: dict[str, str] = {
    "int": "verity_int",
    "float": "verity_float",
    "bool": "verity_bool",
    "str": "verity_str",
    "None": "verity_unit",
}

#: Union member -> tag constant for each variant of both algebraic data types.
ADT_MEMBERS: dict[str, tuple[tuple[str, str], ...]] = {
    "Option": (("some", "VRT_OPTION_SOME"), ("nothing", "VRT_OPTION_NOTHING")),
    "Result": (("ok", "VRT_RESULT_OK"), ("err", "VRT_RESULT_ERR")),
}


class NativeError(VerityRuntimeError):
    """Raised when a module leaves the native (C99) subset.

    Attributes:
        message: Human readable explanation, without position information.
        node: The offending AST node, when one is known.
        path: Source path of the module being lowered.
        lineno: Line of ``node`` (``0`` when unknown).
    """

    def __init__(
        self,
        message: str,
        *,
        node: object | None = None,
        path: str | None = None,
        phase: str = "native",
    ) -> None:
        super().__init__(message, phase=phase)
        self.node = node
        self.path = path
        self.lineno = int(getattr(node, "lineno", 0) or 0)

    def __str__(self) -> str:
        if self.lineno:
            return f"{self.message} (line {self.lineno})"
        return self.message


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def _is_compound(type_: VerityType) -> bool:
    """``True`` for the types whose C spelling is ``verity_<mangled name>``."""
    return type_.is_adt or type_.name in ("list", "tuple", "dict")


def mangle(type_: VerityType) -> str:
    """Return the identifier fragment naming ``type_`` in generated C.

    ``int`` -> ``int``, ``Option[int]`` -> ``Option_int``,
    ``Result[int, str]`` -> ``Result_int_str``,
    ``list[int]`` -> ``list_int``, ``tuple[int, ...]`` -> ``tuple_int``,
    ``dict[str, int]`` -> ``dict_str_int``,
    ``Option[list[str]]`` -> ``Option_list_str``.
    """
    if _is_compound(type_):
        parts = [type_.name] + [mangle(argument) for argument in type_.args]
        return "_".join(parts)
    return type_.name


def c_name(type_: VerityType) -> str:
    """Return the C type name for ``type_`` (``int`` -> ``verity_int``)."""
    if _is_compound(type_):
        return f"verity_{mangle(type_)}"
    try:
        return SCALAR_CTYPES[type_.name]
    except KeyError:
        raise NativeError(f"{type_} has no native representation") from None


def ctype(type_: VerityType, registry: TypeRegistry | None = None) -> str:
    """Return the C spelling of ``type_``, registering it when needed.

    Args:
        type_: The type to spell.
        registry: The unit's type registry, when the caller has one.  Lists,
            dicts and tagged unions are recorded there so that the emitted unit
            contains their ``typedef`` and the inline helpers that use them; a
            user class is spelled ``verity_<Name>`` once the unit has declared it.
    """
    if registry is not None:
        if registry.records.holds(type_):
            return f"verity_{type_.name}"
        if _is_compound(type_):
            registry.register(type_)
    return c_name(type_)


def container_item(
    type_: VerityType, records: RecordRegistry | None = None
) -> VerityType | None:
    """Return the one item (or value) type of a native container, else ``None``.

    ``list[T]`` and ``tuple[T, ...]`` hold one item type and ``dict[str, V]``
    one value type.  The item is native when the runtime can store, compare and
    render it, which :func:`item_kind` decides: a scalar qualifies, and so does
    another container, because ``list[list[int]]`` stores ``verity_list_int``
    handles exactly the way a list of strings stores handles of strings.  An
    ``Option`` or a bare ``list`` does not: the first has no fixed size to store
    and the last names no item type at all.

    A class instance qualifies when ``records`` says the name is a record the
    unit declares -- "an instance of a class" and "an instance of an undeclared
    name" are the same :class:`VerityType`, so only the caller knows which it is.
    """
    if type_.name in ("list", "tuple"):
        if len(type_.args) != 1:
            return None
        item = type_.args[0]
        return item if item_kind(item, records) is not None else None
    if type_.name == "dict":
        if len(type_.args) != 2:
            return None
        key, value = type_.args
        if key.args or key.name != "str":
            return None
        return value if item_kind(value, records) is not None else None
    return None


def list_element(
    type_: VerityType, records: RecordRegistry | None = None
) -> VerityType | None:
    """Return ``T`` when ``type_`` is a native ``list[T]``, else ``None``.

    A native list holds ``int``, ``float``, ``bool``, ``str``, an instance of a
    class the unit declares or another native container; a list of anything else
    (an ``Option``) is not native and is reported as such.
    """
    if type_.name != "list" or len(type_.args) != 1:
        return None
    return container_item(type_, records)


def tuple_element(
    type_: VerityType, records: RecordRegistry | None = None
) -> VerityType | None:
    """Return ``T`` when ``type_`` is a native ``tuple[T, ...]``, else ``None``.

    A native tuple holds the same item types a native list does, containers and
    class instances included; a tuple of ``Option`` has no native representation
    and is reported as such.  Only the homogeneous spelling lowers: an
    annotation such as ``tuple[str, int]`` stores two arguments and is refused,
    because a native tuple is one runtime sequence of one item type.
    """
    if type_.name != "tuple" or len(type_.args) != 1:
        return None
    return container_item(type_, records)


def dict_types(
    type_: VerityType, records: RecordRegistry | None = None
) -> tuple[VerityType, VerityType] | None:
    """Return ``(str, V)`` when ``type_`` is a native ``dict[str, V]``.

    A native dict is keyed by ``str`` -- the runtime compares keys by length and
    bytes, which is only a total order for text -- and holds the same value
    types a native list holds, containers and class instances included.  Anything
    else (an ``int`` key, an ``Option`` value) is not native.
    """
    if type_.name != "dict" or len(type_.args) != 2:
        return None
    key = type_.args[0]
    if key.args or key.name != "str":
        return None
    value = container_item(type_, records)
    if value is None:
        return None
    return key, value


def is_native_type(
    type_: VerityType, records: RecordRegistry | None = None
) -> bool:
    """``True`` when ``type_`` can be represented in generated C."""
    if type_.name in SCALAR_CTYPES:
        return len(type_.args) == 0
    if records is not None and records.holds(type_):
        return True
    if type_.name == "list":
        return list_element(type_, records) is not None
    if type_.name == "tuple":
        return tuple_element(type_, records) is not None
    if type_.name == "dict":
        return dict_types(type_, records) is not None
    if type_.is_option:
        return len(type_.args) == 1 and is_native_type(type_.args[0], records)
    if type_.is_result:
        return len(type_.args) == 2 and all(
            is_native_type(argument, records) for argument in type_.args
        )
    return False


def native_type(
    type_: VerityType,
    *,
    records: RecordRegistry | None = None,
    node: object | None = None,
    what: str = "value",
) -> VerityType:
    """Return ``type_`` when it lowers natively; raise :class:`NativeError` else."""
    if is_native_type(type_, records):
        return type_
    raise NativeError(
        f"{what} of type {type_} cannot be lowered to native code: the native "
        "backend supports int, float, bool, str, None, list[T], tuple[T, ...], "
        "dict[str, T], Option[T] and Result[T, E], and a class instance inside "
        "any of those containers",
        node=node,
    )


def _records_of(registry: TypeRegistry | None) -> RecordRegistry | None:
    """Return the record registry of ``registry``, when the caller has a unit."""
    return None if registry is None else registry.records


def zero_expression(type_: VerityType, registry: TypeRegistry | None = None) -> str:
    """Return a C expression for the zero value of ``type_``."""
    name = type_.name
    records = _records_of(registry)
    if name == "int":
        return "0"
    if name == "float":
        return "0.0"
    if name == "bool":
        return "false"
    if name == "str":
        return '\"\"'
    if name == "None":
        return "VRT_UNIT"
    if name == "list":
        if list_element(type_, records) is None:
            raise NativeError(
                f"{type_} has no native zero value: a native list holds "
                + ", ".join(LIST_ITEM_TYPES)
                + " items, or an instance of a class the unit declares"
            )
        if registry is not None:
            registry.register(type_)
            return f"{c_name(type_)}_new()"
        raise NativeError(
            f"{type_} has no zero value on its own: a list literal allocates, so "
            "it needs the unit's type registry"
        )
    if name == "tuple":
        if tuple_element(type_, records) is None:
            raise NativeError(
                f"{type_} has no native zero value: a native tuple holds "
                + ", ".join(TUPLE_ITEM_TYPES)
                + " items, or an instance of a class the unit declares"
            )
        if registry is not None:
            registry.register(type_)
            return f"{c_name(type_)}_new()"
        raise NativeError(
            f"{type_} has no zero value on its own: a tuple literal allocates, so "
            "it needs the unit's type registry"
        )
    if name == "dict":
        if dict_types(type_, records) is None:
            raise NativeError(
                f"{type_} has no native zero value: a native dict is keyed by str "
                "and holds " + ", ".join(DICT_VALUE_TYPES) + " values, or an "
                "instance of a class the unit declares"
            )
        if registry is not None:
            registry.register(type_)
            return f"{c_name(type_)}_new()"
        raise NativeError(
            f"{type_} has no zero value on its own: a dict literal allocates, so "
            "it needs the unit's type registry"
        )
    if type_.is_adt and registry is not None:
        registry.register(type_)
        return f"verity_zero_{mangle(type_)}()"
    if registry is not None and registry.records.holds(type_):
        # A record declared without a value is never bound, so its zero value is
        # the dead handle every accessor traps on.
        return f"verity_{type_.name}_unset()"
    raise NativeError(f"{type_} has no native zero value")


# ---------------------------------------------------------------------------
# Tagged unions
# ---------------------------------------------------------------------------


@dataclass
class AdtRegistry:
    """Collect the tagged unions a module needs and emit their C support code.

    Types are stored in dependency order: registering ``Option[Option[int]]``
    registers ``Option[int]`` first, so the generated ``typedef`` block always
    compiles top to bottom.

    Attributes:
        _types: Mangled name -> type, in emission order.
    """

    _types: dict[str, VerityType] = field(default_factory=dict)

    # -- collection ------------------------------------------------------

    def register(
        self, type_: VerityType, records: RecordRegistry | None = None
    ) -> str:
        """Record ``type_`` (and its arguments) and return its C struct name.

        Args:
            type_: The union to record.
            records: The unit's records, which is how a payload the model cannot
                name -- a class instance, or a container of them -- is known to
                be native.
        """
        if not type_.is_adt:
            raise NativeError(f"{type_} is not an algebraic data type")
        expected = 1 if type_.is_option else 2
        if len(type_.args) != expected:
            raise NativeError(
                f"{type_} needs its type arguments to be lowered to native code; "
                f"write {type_.name}[{'int' if expected == 1 else 'int, str'}]"
            )
        for argument in type_.args:
            if argument.is_adt:
                self.register(argument, records)
            elif records is not None and records.holds(argument):
                continue
            else:
                native_type(
                    argument, records=records, what=f"type argument of {type_}"
                )
        self._types.setdefault(mangle(type_), type_)
        return f"verity_{mangle(type_)}"

    @property
    def types(self) -> tuple[VerityType, ...]:
        """Every registered type, in emission order."""
        return tuple(self._types.values())

    def __len__(self) -> int:
        return len(self._types)

    def __iter__(self):
        return iter(self._types.values())

    def __contains__(self, type_: VerityType) -> bool:
        return mangle(type_) in self._types

    # -- emission --------------------------------------------------------

    def definitions(self) -> str:
        """Return the C typedefs plus helpers for every registered type."""
        blocks = [self.definition(type_) for type_ in self._types.values()]
        return "\n\n".join(blocks)

    def definition(self, type_: VerityType) -> str:
        """Return the C typedefs plus helpers for one registered union."""
        return self._definition(type_)

    def _definition(self, type_: VerityType) -> str:
        suffix = mangle(type_)
        name = f"verity_{suffix}"
        payloads = [_union_payload(argument) for argument in type_.args]
        if type_.is_option:
            body = [
                _typedef(type_, name, [("some", payloads[0])]),
                _constructor(name, "some", payloads[0], "VRT_OPTION_SOME",
                             f"verity_some_{suffix}"),
                _nothing(name, f"verity_nothing_{suffix}"),
                _zero_option(name, f"verity_zero_{suffix}", f"verity_nothing_{suffix}"),
                _predicate(name, "VRT_OPTION_SOME", f"verity_is_some_{suffix}"),
                _predicate(name, "VRT_OPTION_NOTHING", f"verity_is_none_{suffix}"),
                _accessor(name, payloads[0], "some", "VRT_OPTION_SOME",
                          "cannot unwrap Nothing", f"verity_unwrap_{suffix}"),
                _unwrap_or(name, payloads[0], "some", "VRT_OPTION_SOME",
                           f"verity_unwrap_or_{suffix}"),
            ]
        else:
            body = [
                _typedef(type_, name, [("ok", payloads[0]), ("err", payloads[1])]),
                _constructor(name, "ok", payloads[0], "VRT_RESULT_OK",
                             f"verity_ok_{suffix}"),
                _constructor(name, "err", payloads[1], "VRT_RESULT_ERR",
                             f"verity_err_{suffix}"),
                _zero_result(name, f"verity_zero_{suffix}"),
                _predicate(name, "VRT_RESULT_OK", f"verity_is_ok_{suffix}"),
                _predicate(name, "VRT_RESULT_ERR", f"verity_is_err_{suffix}"),
                _accessor(name, payloads[0], "ok", "VRT_RESULT_OK",
                          "cannot unwrap Err", f"verity_unwrap_{suffix}"),
                _accessor(name, payloads[1], "err", "VRT_RESULT_ERR",
                          "cannot unwrap_error Ok",
                          f"verity_unwrap_error_{suffix}"),
                _unwrap_or(name, payloads[0], "ok", "VRT_RESULT_OK",
                           f"verity_unwrap_or_{suffix}"),
            ]
        return "\n\n".join(body)


# ---------------------------------------------------------------------------
# Lists
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ItemKind:
    """How one container item type is stored, compared and rendered.

    Attributes:
        spelling: The C spelling of a single item.
        equal: Build ``left == right``; the membership test, ``index``,
            ``count``, ``remove``, sequence ``==`` and the trapping accessors all
            use it.
        before: Build ``left < right``, the order ``sort()`` uses, or ``None``
            when the runtime cannot order the item -- a container has no
            comparator yet, so sorting a ``list[list[int]]`` is refused rather
            than lowered onto one that does not exist.
        render: Build ``repr(item)``, which is what a sequence display shows.
    """

    spelling: str
    equal: Callable[[str, str], str]
    before: Callable[[str, str], str] | None
    render: Callable[[str], str]


#: Scalar item type -> how the generated C handles one item, in documentation order.
_ITEM_KINDS: dict[str, _ItemKind] = {
    "int": _ItemKind(
        "verity_int",
        lambda left, right: f"({left} == {right})",
        lambda left, right: f"({left} < {right})",
        lambda item: f"verity_str_from_int({item})",
    ),
    "float": _ItemKind(
        "verity_float",
        lambda left, right: f"({left} == {right})",
        lambda left, right: f"({left} < {right})",
        lambda item: f"verity_str_from_double({item})",
    ),
    "bool": _ItemKind(
        "verity_bool",
        lambda left, right: f"({left} == {right})",
        lambda left, right: f"({left} < {right})",
        lambda item: f"verity_str_from_bool({item})",
    ),
    "str": _ItemKind(
        "verity_str",
        lambda left, right: f"verity_str_eq({left}, {right})",
        lambda left, right: f"(verity_str_compare({left}, {right}) < 0)",
        lambda item: f"verity_str_repr({item})",
    ),
}


def _record_item_kind(type_: VerityType) -> _ItemKind:
    """Return how generated C stores one item that is a class instance.

    A record value is the ``verity_<Name>`` handle the unit already declares, so a
    container stores the handle the way it stores a string: two containers that
    name one instance keep naming it, exactly like the VM.  Comparison is the
    record's own identity ``==`` and the rendering is the ``<Name object>`` text
    the VM prints, so a display, ``in``, ``index``, ``count``, ``remove`` and
    sequence ``==`` all answer as they do on the bytecode machine.
    """
    name = f"verity_{type_.name}"
    return _ItemKind(
        name,
        lambda left, right: f"{name}_equal({left}, {right})",
        None,
        lambda item: f"{name}_text({item})",
    )


def item_kind(
    type_: VerityType, records: RecordRegistry | None = None
) -> _ItemKind | None:
    """Return how the generated C handles one ``type_`` item, or ``None``.

    A scalar item is one of the four value types the runtime spells; a container
    item is a handle into the list table, which is what a ``list[T]`` display
    already returns, so ``list[list[int]]`` stores ``verity_list_int`` handles and
    the inner list keeps the aliasing the VM gives it; and an item ``records``
    knows is a record stores that record's handle.  A container item has no
    ordering: ``before`` is ``None``, and ``sort()`` is refused for it.
    """
    if records is not None and records.holds(type_):
        return _record_item_kind(type_)
    if not type_.args:
        return _ITEM_KINDS.get(type_.name)
    if container_item(type_, records) is None:
        return None
    name = f"verity_{mangle(type_)}"
    return _ItemKind(
        name,
        lambda left, right: f"{name}_equal({left}, {right})",
        None,
        lambda item: f"{name}_text({item})",
    )


def item_is_orderable(
    type_: VerityType, records: RecordRegistry | None = None
) -> bool:
    """``True`` when the runtime can order ``type_`` items with ``<``."""
    kind = item_kind(type_, records)
    return kind is not None and kind.before is not None


#: The spellings of the container item types a native container can hold.
_CONTAINER_ITEM_SPELLINGS: tuple[str, ...] = (
    "list[T]",
    "tuple[T, ...]",
    "dict[str, T]",
)

#: The item types a native ``list[T]`` can hold, in documentation order.
LIST_ITEM_TYPES: tuple[str, ...] = tuple(_ITEM_KINDS) + _CONTAINER_ITEM_SPELLINGS

#: The item types a native ``tuple[T, ...]`` can hold, in documentation order.
TUPLE_ITEM_TYPES: tuple[str, ...] = tuple(_ITEM_KINDS) + _CONTAINER_ITEM_SPELLINGS

#: The value types a native ``dict[str, V]`` can hold, in documentation order.
DICT_VALUE_TYPES: tuple[str, ...] = tuple(_ITEM_KINDS) + _CONTAINER_ITEM_SPELLINGS



def _declare_nested(unit: TypeRegistry | None, type_: VerityType) -> None:
    """Record the container types ``type_`` stores before it declares its own.

    A ``list[list[int]]`` item is one ``verity_list_int`` handle, so the inner
    list's struct and helpers must come first in the emitted unit; registering
    the item here is what keeps the generated C compiling top to bottom.
    """
    if unit is None:
        return
    for argument in type_.args:
        if _is_compound(argument):
            unit.register(argument)


@dataclass
class ListRegistry:
    """Collect the ``list[T]`` instantiations one translation unit needs.

    Each instantiation declares a handle struct plus the inline helpers the
    lowering calls, all spelled with the mangled type: ``list[int]`` declares
    ``verity_list_int`` and ``verity_list_int_new``, ``verity_list_int_push``, ...

    Attributes:
        _types: Mangled name -> type, in emission order.
        unit: The registry that owns this one, which is how a list of lists gets
            the inner list declared before itself.  ``None`` for a bare
            registry, which then only accepts scalar items.
    """

    _types: dict[str, VerityType] = field(default_factory=dict)
    unit: TypeRegistry | None = field(default=None, repr=False)

    # -- collection ------------------------------------------------------

    def _unit_records(self) -> RecordRegistry | None:
        """The unit's records, or ``None`` for a bare registry.

        A container registry never invents item types, so this is how it learns
        that ``list[Point]`` names a record the unit declares.
        """
        return None if self.unit is None else self.unit.records

    def register(self, type_: VerityType) -> str:
        """Record ``list[T]`` and return its C struct name."""
        if list_element(type_, self._unit_records()) is None:
            raise NativeError(
                f"{type_} cannot be lowered to native code: a native list holds "
                + ", ".join(LIST_ITEM_TYPES)
                + " items, or an instance of a class the unit declares, and an "
                "Option needs the boxed representation the runtime does not have"
            )
        _declare_nested(self.unit, type_)
        self._types.setdefault(mangle(type_), type_)
        return c_name(type_)

    @property
    def types(self) -> tuple[VerityType, ...]:
        """Every registered list type, in emission order."""
        return tuple(self._types.values())

    def __len__(self) -> int:
        return len(self._types)

    def __iter__(self):
        return iter(self._types.values())

    def __contains__(self, type_: VerityType) -> bool:
        return mangle(type_) in self._types

    # -- emission --------------------------------------------------------

    def definitions(self) -> str:
        """Return the C struct plus helpers for every registered list."""
        records = self._unit_records()
        blocks = [_list_definition(type_, records) for type_ in self._types.values()]
        return "\n\n".join(blocks)


def _list_definition(
    type_: VerityType, records: RecordRegistry | None = None
) -> str:
    """Return the C handle struct and inline helpers for ``list[T]``."""
    element = type_.args[0]
    kind = item_kind(element, records)
    assert kind is not None
    name = f"verity_{mangle(type_)}"
    helpers = [
        _list_struct(type_, name),
        _list_new(name, kind.spelling),
        _list_len(name),
        _list_get(name, kind.spelling),
        _list_set(name, kind.spelling),
        _list_push(name, kind.spelling),
        _list_extend(name),
        _list_insert(name, kind.spelling),
        _list_pop(name, kind.spelling),
        _list_index(name, kind),
        _list_count(name, kind),
        _list_contains(name, kind),
        _list_remove(name, kind.spelling),
        _list_reverse(name),
    ]
    if kind.before is not None:
        # A list of containers has no comparator to sort with, so the accessor
        # is not emitted at all and the lowering refuses ``sort()`` for it.
        order = f"verity__order_{mangle(element)}"
        helpers.append(_list_comparator(order, kind))
        helpers.append(_list_sort(name, order))
    helpers.extend(
        [
            _list_clear(name),
            _list_copy(name),
            _list_slice(name),
            _list_equal(name, kind),
            _list_text(name, kind),
        ]
    )
    return "\n\n".join(helpers)


def _list_struct(type_: VerityType, name: str) -> str:
    """Return the ``typedef struct`` naming one runtime list (or tuple)."""
    return "\n".join(
        [
            f"/* {type_} */",
            f"typedef struct {name} {{",
            "    verity_int handle;           /* 1-based index into the list table */",
            f"}} {name};",
        ]
    )


def _list_new(name: str, item: str) -> str:
    """Return the allocator for one list (or tuple) type."""
    return "\n".join(
        [
            f"static inline {name} {name}_new(void) {{",
            f"    {name} result;",
            f"    result.handle = verity__list_new(sizeof({item}));",
            "    return result;",
            "}",
        ]
    )


def _list_len(name: str) -> str:
    """Return the length accessor for one list (or tuple) type."""
    return "\n".join(
        [
            f"static inline verity_int {name}_len({name} value) {{",
            "    return (verity_int)verity__list_at(value.handle)->length;",
            "}",
        ]
    )


def _list_get(name: str, item: str, noun: str = "list") -> str:
    """Return the trapping read accessor for one list (or tuple) type."""
    cast = f"*({item} *)verity__list_slot(verity__list_at(value.handle),"
    return "\n".join(
        [
            f"static inline {item} {name}_get({name} value, verity_int index) {{",
            f"    return {cast}",
            f'                     index, "{noun} index out of range");',
            "}",
        ]
    )


def _list_set(name: str, item: str) -> str:
    """Return the trapping write accessor for one list type."""
    cast = f"*({item} *)verity__list_slot(verity__list_at(value.handle),"
    return "\n".join(
        [
            (
                f"static inline void {name}_set({name} value, verity_int index, "
                f"{item} item) {{"
            ),
            f"    {cast}",
            '                     index, "list assignment index out of range") = item;',
            "}",
        ]
    )


def _list_push(name: str, item: str) -> str:
    """Return the ``append`` accessor for one list (or tuple) type.

    A tuple display pushes its items through this accessor before the value is
    bound, which is the only push a tuple ever sees.
    """
    return "\n".join(
        [
            f"static inline void {name}_push({name} value, {item} item) {{",
            f"    *({item} *)verity__list_push(verity__list_at(value.handle)) = item;",
            "}",
        ]
    )


def _list_extend(name: str) -> str:
    """Return the ``extend`` accessor for one list type."""
    return "\n".join(
        [
            f"static inline void {name}_extend({name} value, {name} other) {{",
            "    verity__list_extend(verity__list_at(value.handle),",
            "                     verity__list_at(other.handle));",
            "}",
        ]
    )


def _list_insert(name: str, item: str) -> str:
    """Return the ``insert`` accessor for one list type."""
    return "\n".join(
        [
            (
                f"static inline void {name}_insert({name} value, verity_int index, "
                f"{item} item) {{"
            ),
            "    verity__list_insert(verity__list_at(value.handle), index, &item);",
            "}",
        ]
    )


def _list_pop(name: str, item: str) -> str:
    """Return the ``pop`` accessor for one list type."""
    return "\n".join(
        [
            f"static inline {item} {name}_pop({name} value, verity_int index) {{",
            f"    {item} item;",
            "    verity__list_pop(verity__list_at(value.handle), index, &item,",
            '                   "pop index out of range");',
            "    return item;",
            "}",
        ]
    )


def _list_index(name: str, kind: _ItemKind, noun: str = "list") -> str:
    """Return the trapping ``index`` accessor for one list (or tuple) type."""
    item = kind.spelling
    test = kind.equal("candidate", "item")
    scan = [
        "    for (offset = 0u; offset < list->length; ++offset) {",
        f"        {item} candidate = *({item} *)verity__list_item(list, offset);",
        f"        if ({test}) {{",
    ]
    return "\n".join(
        [
            f"static inline verity_int {name}_index({name} value, {item} item) {{",
            "    verity__list *list = verity__list_at(value.handle);",
            "    size_t offset;",
            *scan,
            "            return (verity_int)offset;",
            "        }",
            "    }",
            f'    verity_trap("{noun}.index(x): x is not in {noun}", NULL, 0);',
            "    return -1;",
            "}",
        ]
    )


def _list_count(name: str, kind: _ItemKind) -> str:
    """Return the ``count`` accessor for one list (or tuple) type."""
    item = kind.spelling
    test = kind.equal("candidate", "item")
    return "\n".join(
        [
            f"static inline verity_int {name}_count({name} value, {item} item) {{",
            "    verity__list *list = verity__list_at(value.handle);",
            "    size_t offset;",
            "    verity_int seen = 0;",
            "    for (offset = 0u; offset < list->length; ++offset) {",
            f"        {item} candidate = *({item} *)verity__list_item(list, offset);",
            f"        if ({test}) {{",
            "            seen += 1;",
            "        }",
            "    }",
            "    return seen;",
            "}",
        ]
    )


def _list_contains(name: str, kind: _ItemKind) -> str:
    """Return the ``in`` test for one list (or tuple) type."""
    item = kind.spelling
    test = kind.equal("candidate", "item")
    return "\n".join(
        [
            f"static inline verity_bool {name}_contains({name} value, {item} item) {{",
            "    verity__list *list = verity__list_at(value.handle);",
            "    size_t offset;",
            "    for (offset = 0u; offset < list->length; ++offset) {",
            f"        {item} candidate = *({item} *)verity__list_item(list, offset);",
            f"        if ({test}) {{",
            "            return true;",
            "        }",
            "    }",
            "    return false;",
            "}",
        ]
    )


def _list_remove(name: str, item: str) -> str:
    """Return the ``remove`` accessor for one list type."""
    return "\n".join(
        [
            f"static inline void {name}_remove({name} value, {item} item) {{",
            "    verity__list_remove(verity__list_at(value.handle),",
            f"                     (size_t){name}_index(value, item));",
            "}",
        ]
    )


def _list_reverse(name: str) -> str:
    """Return the ``reverse`` accessor for one list type."""
    return "\n".join(
        [
            f"static inline void {name}_reverse({name} value) {{",
            "    verity__list_reverse(verity__list_at(value.handle));",
            "}",
        ]
    )


def _list_comparator(order: str, kind: _ItemKind) -> str:
    """Return the item order function ``sort`` passes to the runtime."""
    item = kind.spelling
    before = kind.before
    assert before is not None
    return "\n".join(
        [
            f"static int {order}(const void *left, const void *right) {{",
            f"    {item} first = *(const {item} *)left;",
            f"    {item} second = *(const {item} *)right;",
            f"    if {before('first', 'second')} {{",
            "        return -1;",
            "    }",
            f"    return {kind.equal('first', 'second')} ? 0 : 1;",
            "}",
        ]
    )


def _list_sort(name: str, order: str) -> str:
    """Return the ``sort`` accessor for one list type."""
    return "\n".join(
        [
            f"static inline void {name}_sort({name} value) {{",
            f"    verity__list_sort(verity__list_at(value.handle), {order});",
            "}",
        ]
    )


def _list_clear(name: str) -> str:
    """Return the ``clear`` accessor for one list type."""
    return "\n".join(
        [
            f"static inline void {name}_clear({name} value) {{",
            "    verity__list_clear(verity__list_at(value.handle));",
            "}",
        ]
    )


def _list_copy(name: str) -> str:
    """Return the ``copy`` accessor for one list type."""
    return "\n".join(
        [
            f"static inline {name} {name}_copy({name} value) {{",
            f"    {name} result;",
            "    result.handle = verity__list_copy(verity__list_at(value.handle));",
            "    return result;",
            "}",
        ]
    )


def _list_slice(name: str) -> str:
    """Return the slicing accessor for one list (or tuple) type."""
    return "\n".join(
        [
            f"static inline {name} {name}_slice({name} value, verity_int start,",
            "                          verity_int stop) {",
            f"    {name} result;",
            "    result.handle = verity__list_slice(verity__list_at(value.handle),",
            "                                   start, stop);",
            "    return result;",
            "}",
        ]
    )


def _list_equal(name: str, kind: _ItemKind) -> str:
    """Return the ``==`` helper for one list (or tuple) type."""
    item = kind.spelling
    test = kind.equal("a", "b")
    return "\n".join(
        [
            f"static inline verity_bool {name}_equal({name} left, {name} right) {{",
            "    verity__list *first = verity__list_at(left.handle);",
            "    verity__list *second = verity__list_at(right.handle);",
            "    size_t offset;",
            "    if (first->length != second->length) {",
            "        return false;",
            "    }",
            "    for (offset = 0u; offset < first->length; ++offset) {",
            f"        {item} a = *({item} *)verity__list_item(first, offset);",
            f"        {item} b = *({item} *)verity__list_item(second, offset);",
            f"        if (!{test}) {{",
            "            return false;",
            "        }",
            "    }",
            "    return true;",
            "}",
        ]
    )


def _list_text(name: str, kind: _ItemKind) -> str:
    """Return the ``repr`` helper for one list type."""
    item = kind.spelling
    render = kind.render(f"*({item} *)verity__list_item(list, offset)")
    return "\n".join(
        [
            f"static inline verity_str {name}_text({name} value) {{",
            "    verity__list *list = verity__list_at(value.handle);",
            "    verity_int buffer = verity_buf_new();",
            "    size_t offset;",
            '    verity_buf_append(buffer, "[");',
            "    for (offset = 0u; offset < list->length; ++offset) {",
            "        if (offset > 0u) {",
            '            verity_buf_append(buffer, ", ");',
            "        }",
            f"        verity_buf_append(buffer, {render});",
            "    }",
            '    verity_buf_append(buffer, "]");',
            "    return verity_buf_text(buffer);",
            "}",
        ]
    )


# ---------------------------------------------------------------------------
# Tuples
# ---------------------------------------------------------------------------


@dataclass
class TupleRegistry:
    """Collect the ``tuple[T, ...]`` instantiations one unit needs.

    A tuple is one runtime sequence, like a list, but it is spelled with its own
    handle struct: ``verity_tuple_int`` and ``verity_list_int`` are different types to
    the C compiler, so a tuple value cannot be passed where a list is expected
    and the mix is caught by the lowering without a runtime check.

    Attributes:
        _types: Mangled name -> type, in emission order.
        unit: The registry that owns this one, so a tuple of tuples declares the
            inner tuple first.  ``None`` for a bare registry.
    """

    _types: dict[str, VerityType] = field(default_factory=dict)
    unit: TypeRegistry | None = field(default=None, repr=False)

    # -- collection ------------------------------------------------------

    def _unit_records(self) -> RecordRegistry | None:
        """The unit's records, or ``None`` for a bare registry."""
        return None if self.unit is None else self.unit.records

    def register(self, type_: VerityType) -> str:
        """Record ``tuple[T, ...]`` and return its C struct name."""
        if tuple_element(type_, self._unit_records()) is None:
            raise NativeError(
                f"{type_} cannot be lowered to native code: a native tuple holds "
                + ", ".join(TUPLE_ITEM_TYPES)
                + " items, or an instance of a class the unit declares, and is "
                "homogeneous, so `tuple[T, ...]` is the only spelling it has"
            )
        _declare_nested(self.unit, type_)
        self._types.setdefault(mangle(type_), type_)
        return c_name(type_)

    @property
    def types(self) -> tuple[VerityType, ...]:
        """Every registered tuple type, in emission order."""
        return tuple(self._types.values())

    def __len__(self) -> int:
        return len(self._types)

    def __iter__(self):
        return iter(self._types.values())

    def __contains__(self, type_: VerityType) -> bool:
        return mangle(type_) in self._types

    # -- emission --------------------------------------------------------

    def definitions(self) -> str:
        """Return the C struct plus helpers for every registered tuple."""
        records = self._unit_records()
        blocks = [_tuple_definition(type_, records) for type_ in self._types.values()]
        return "\n\n".join(blocks)


def _tuple_definition(
    type_: VerityType, records: RecordRegistry | None = None
) -> str:
    """Return the C handle struct and the read-only helpers of one tuple.

    Only the read half of the list helpers is emitted -- ``_new``, ``_len``,
    ``_get``, ``_slice``, ``_index``, ``_count``, ``_contains``, ``_equal`` and
    ``_text`` -- plus ``_push``, which is how a display and ``tuple(xs)`` fill a
    fresh tuple before it is bound.  There is no ``_set``, ``insert``, ``pop``,
    ``sort`` or ``reverse``, because no Verity operation mutates a tuple.  The names
    carry the tuple's own mangled spelling (``verity_tuple_int_get``), so the two
    containers never share an accessor.
    """
    element = type_.args[0]
    kind = item_kind(element, records)
    assert kind is not None
    name = f"verity_{mangle(type_)}"
    return "\n\n".join(
        [
            _list_struct(type_, name),
            _list_new(name, kind.spelling),
            _list_len(name),
            _list_get(name, kind.spelling, "tuple"),
            _list_push(name, kind.spelling),
            _list_slice(name),
            _list_index(name, kind, "tuple"),
            _list_count(name, kind),
            _list_contains(name, kind),
            _list_equal(name, kind),
            _tuple_text(name, kind),
        ]
    )


def _tuple_text(name: str, kind: _ItemKind) -> str:
    """Return the ``repr`` helper for one tuple type.

    ``repr`` of a tuple is its items between parentheses, with a trailing comma
    when there is exactly one of them: ``(1,)`` is a tuple and ``(1)`` is not,
    which is what the length check after the scan appends.
    """
    item = kind.spelling
    render = kind.render(f"*({item} *)verity__list_item(list, offset)")
    return "\n".join(
        [
            f"static inline verity_str {name}_text({name} value) {{",
            "    verity__list *list = verity__list_at(value.handle);",
            "    verity_int buffer = verity_buf_new();",
            "    size_t offset;",
            '    verity_buf_append(buffer, "(");',
            "    for (offset = 0u; offset < list->length; ++offset) {",
            "        if (offset > 0u) {",
            '            verity_buf_append(buffer, ", ");',
            "        }",
            f"        verity_buf_append(buffer, {render});",
            "    }",
            "    if (list->length == 1u) {",
            '        verity_buf_append(buffer, ",");',
            "    }",
            '    verity_buf_append(buffer, ")");',
            "    return verity_buf_text(buffer);",
            "}",
        ]
    )


# ---------------------------------------------------------------------------
# Dictionaries
# ---------------------------------------------------------------------------


@dataclass
class DictRegistry:
    """Collect the ``dict[str, V]`` instantiations one translation unit needs.

    Each instantiation declares a handle struct plus the inline helpers the
    lowering calls, all spelled with the mangled type: ``dict[str, int]``
    declares ``verity_dict_str_int`` and ``verity_dict_str_int_new``,
    ``verity_dict_str_int_get``, ``verity_dict_str_int_set``, ...

    Attributes:
        _types: Mangled name -> type, in emission order.
        unit: The registry that owns this one, so a dict of lists declares the
            list first.  ``None`` for a bare registry.
    """

    _types: dict[str, VerityType] = field(default_factory=dict)
    unit: TypeRegistry | None = field(default=None, repr=False)

    # -- collection ------------------------------------------------------

    def _unit_records(self) -> RecordRegistry | None:
        """The unit's records, or ``None`` for a bare registry."""
        return None if self.unit is None else self.unit.records

    def register(self, type_: VerityType) -> str:
        """Record ``dict[str, V]`` and return its C struct name."""
        if dict_types(type_, self._unit_records()) is None:
            raise NativeError(
                f"{type_} cannot be lowered to native code: a native dict is keyed "
                "by str and holds " + ", ".join(DICT_VALUE_TYPES) + " values, or "
                "an instance of a class the unit declares"
            )
        _declare_nested(self.unit, type_)
        self._types.setdefault(mangle(type_), type_)
        return c_name(type_)

    @property
    def types(self) -> tuple[VerityType, ...]:
        """Every registered dict type, in emission order."""
        return tuple(self._types.values())

    def __len__(self) -> int:
        return len(self._types)

    def __iter__(self):
        return iter(self._types.values())

    def __contains__(self, type_: VerityType) -> bool:
        return mangle(type_) in self._types

    # -- emission --------------------------------------------------------

    def definitions(self) -> str:
        """Return the C struct plus helpers for every registered dict."""
        records = self._unit_records()
        blocks = [_dict_definition(type_, records) for type_ in self._types.values()]
        return "\n\n".join(blocks)


def _dict_definition(
    type_: VerityType, records: RecordRegistry | None = None
) -> str:
    """Return the C handle struct and inline helpers for ``dict[str, V]``."""
    value = type_.args[1]
    kind = item_kind(value, records)
    assert kind is not None
    name = f"verity_{mangle(type_)}"
    return "\n\n".join(
        [
            _dict_struct(type_, name),
            _dict_new(name, kind.spelling),
            _dict_len(name),
            _dict_get(name, kind.spelling),
            _dict_set(name, kind.spelling),
            _dict_has(name),
            _dict_get_or(name, kind.spelling),
            _dict_pop(name, kind.spelling),
            _dict_pop_or(name, kind.spelling),
            _dict_setdefault(name, kind.spelling),
            _dict_update(name),
            _dict_clear(name),
            _dict_copy(name),
            _dict_key_at(name),
            _dict_equal(name, kind),
            _dict_text(name, kind),
        ]
    )


def _dict_struct(type_: VerityType, name: str) -> str:
    """Return the ``typedef struct`` naming one runtime dict."""
    return "\n".join(
        [
            f"/* {type_} */",
            f"typedef struct {name} {{",
            "    verity_int handle;           /* 1-based index into the dict table */",
            f"}} {name};",
        ]
    )


def _dict_new(name: str, value: str) -> str:
    """Return the allocator for one dict type."""
    return "\n".join(
        [
            f"static inline {name} {name}_new(void) {{",
            f"    {name} result;",
            f"    result.handle = verity__dict_new(sizeof({value}));",
            "    return result;",
            "}",
        ]
    )


def _dict_len(name: str) -> str:
    """Return the length accessor for one dict type."""
    return "\n".join(
        [
            f"static inline verity_int {name}_len({name} value) {{",
            "    return (verity_int)verity__dict_at(value.handle)->length;",
            "}",
        ]
    )


def _dict_get(name: str, value: str) -> str:
    """Return the trapping read accessor for one dict type."""
    return "\n".join(
        [
            f"static inline {value} {name}_get({name} value, verity_str key) {{",
            f"    return *({value} *)verity__dict_slot(verity__dict_at(value.handle), key,",
            '                                     "dict key is not present");',
            "}",
        ]
    )


def _dict_set(name: str, value: str) -> str:
    """Return the write accessor for one dict type."""
    return "\n".join(
        [
            (
                f"static inline void {name}_set({name} value, verity_str key, "
                f"{value} item) {{"
            ),
            "    verity__dict_set(verity__dict_at(value.handle), key, &item);",
            "}",
        ]
    )


def _dict_has(name: str) -> str:
    """Return the key-membership accessor for one dict type."""
    return "\n".join(
        [
            f"static inline verity_bool {name}_has({name} value, verity_str key) {{",
            "    return (verity_bool)(verity__dict_find(verity__dict_at(value.handle), key) !=",
            "                      (size_t)-1);",
            "}",
        ]
    )


def _dict_get_or(name: str, value: str) -> str:
    """Return the ``get(key, default)`` accessor for one dict type."""
    return "\n".join(
        [
            (
                f"static inline {value} {name}_get_or({name} value, verity_str key, "
                f"{value} fallback) {{"
            ),
            "    verity__dict *dict = verity__dict_at(value.handle);",
            "    size_t found = verity__dict_find(dict, key);",
            "    if (found == (size_t)-1) {",
            "        return fallback;",
            "    }",
            f"    return *({value} *)verity__dict_value(dict, found);",
            "}",
        ]
    )


def _dict_pop(name: str, value: str) -> str:
    """Return the trapping ``pop(key)`` accessor for one dict type."""
    return "\n".join(
        [
            f"static inline {value} {name}_pop({name} value, verity_str key) {{",
            f"    {value} item;",
            "    verity__dict_pop(verity__dict_at(value.handle), key, &item,",
            '                   "dict key is not present");',
            "    return item;",
            "}",
        ]
    )


def _dict_pop_or(name: str, value: str) -> str:
    """Return the ``pop(key, default)`` accessor for one dict type."""
    return "\n".join(
        [
            (
                f"static inline {value} {name}_pop_or({name} value, verity_str key, "
                f"{value} fallback) {{"
            ),
            "    verity__dict *dict = verity__dict_at(value.handle);",
            "    size_t found = verity__dict_find(dict, key);",
            f"    {value} item;",
            "    if (found == (size_t)-1) {",
            "        return fallback;",
            "    }",
            f"    item = *({value} *)verity__dict_value(dict, found);",
            "    verity__dict_remove(dict, found);",
            "    return item;",
            "}",
        ]
    )


def _dict_setdefault(name: str, value: str) -> str:
    """Return the ``setdefault(key, default)`` accessor for one dict type."""
    return "\n".join(
        [
            (
                f"static inline {value} {name}_setdefault({name} value, verity_str key, "
                f"{value} fallback) {{"
            ),
            "    verity__dict *dict = verity__dict_at(value.handle);",
            "    size_t found = verity__dict_find(dict, key);",
            "    if (found != (size_t)-1) {",
            f"        return *({value} *)verity__dict_value(dict, found);",
            "    }",
            "    verity__dict_set(dict, key, &fallback);",
            "    return fallback;",
            "}",
        ]
    )


def _dict_update(name: str) -> str:
    """Return the ``update(other)`` accessor for one dict type."""
    return "\n".join(
        [
            f"static inline void {name}_update({name} value, {name} other) {{",
            "    verity__dict_merge(verity__dict_at(value.handle),",
            "                    verity__dict_at(other.handle));",
            "}",
        ]
    )


def _dict_clear(name: str) -> str:
    """Return the ``clear`` accessor for one dict type."""
    return "\n".join(
        [
            f"static inline void {name}_clear({name} value) {{",
            "    verity__dict_clear(verity__dict_at(value.handle));",
            "}",
        ]
    )


def _dict_copy(name: str) -> str:
    """Return the ``copy`` accessor for one dict type."""
    return "\n".join(
        [
            f"static inline {name} {name}_copy({name} value) {{",
            f"    {name} result;",
            "    result.handle = verity__dict_copy(verity__dict_at(value.handle));",
            "    return result;",
            "}",
        ]
    )


def _dict_key_at(name: str) -> str:
    """Return the iteration accessor for one dict type (keys in insertion order)."""
    return "\n".join(
        [
            f"static inline verity_str {name}_key_at({name} value, verity_int index) {{",
            "    verity__dict *dict = verity__dict_at(value.handle);",
            "    return verity__dict_key(dict, verity__index_at(dict->length, index,",
            '                                      "dict key index out of range"));',
            "}",
        ]
    )


def _dict_equal(name: str, kind: _ItemKind) -> str:
    """Return the ``==`` helper for one dict type (order-insensitive)."""
    value = kind.spelling
    test = kind.equal("a", "b")
    return "\n".join(
        [
            f"static inline verity_bool {name}_equal({name} left, {name} right) {{",
            "    verity__dict *first = verity__dict_at(left.handle);",
            "    verity__dict *second = verity__dict_at(right.handle);",
            "    size_t offset;",
            "    if (first->length != second->length) {",
            "        return false;",
            "    }",
            "    for (offset = 0u; offset < first->length; ++offset) {",
            "        size_t found = verity__dict_find(second,",
            "                                      verity__dict_key(first, offset));",
            f"        {value} a;",
            f"        {value} b;",
            "        if (found == (size_t)-1) {",
            "            return false;",
            "        }",
            f"        a = *({value} *)verity__dict_value(first, offset);",
            f"        b = *({value} *)verity__dict_value(second, found);",
            f"        if (!{test}) {{",
            "            return false;",
            "        }",
            "    }",
            "    return true;",
            "}",
        ]
    )


def _dict_text(name: str, kind: _ItemKind) -> str:
    """Return the ``repr`` helper for one dict type."""
    value = kind.spelling
    render = kind.render(f"*({value} *)verity__dict_value(dict, offset)")
    return "\n".join(
        [
            f"static inline verity_str {name}_text({name} value) {{",
            "    verity__dict *dict = verity__dict_at(value.handle);",
            "    verity_int buffer = verity_buf_new();",
            "    size_t offset;",
            '    verity_buf_append(buffer, "{");',
            "    for (offset = 0u; offset < dict->length; ++offset) {",
            "        if (offset > 0u) {",
            '            verity_buf_append(buffer, ", ");',
            "        }",
            "        verity_buf_append(buffer, verity_str_repr(verity__dict_key(dict, offset)));",
            '        verity_buf_append(buffer, ": ");',
            f"        verity_buf_append(buffer, {render});",
            "    }",
            '    verity_buf_append(buffer, "}");',
            "    return verity_buf_text(buffer);",
            "}",
        ]
    )


# ---------------------------------------------------------------------------
# Records: user classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecordField:
    """One ``name: type`` field of a user class.

    Attributes:
        name: The field name, as written in the class body.
        type: The native type the field stores.
        default: C expression of the class-level default, or ``None`` when the
            field declares none.  A field without a default starts unset, so
            reading it before an assignment traps.
    """

    name: str
    type: VerityType
    default: str | None = None


@dataclass(frozen=True)
class RecordType:
    """A user class, lowered as a handle over a block of field bytes.

    Attributes:
        name: The class name, which is also the Verity type of its instances.
        fields: The annotated fields, in declaration order.
    """

    name: str
    fields: tuple[RecordField, ...] = ()

    @property
    def type(self) -> VerityType:
        """The Verity type of an instance of this record."""
        return VerityType(self.name)

    @property
    def struct(self) -> str:
        """The C name of the value a program passes around (``verity_Point``)."""
        return f"verity_{self.name}"

    @property
    def data(self) -> str:
        """The C name of the struct holding the fields (``verity__Point_data``)."""
        return f"verity__{self.name}_data"

    def field(self, name: str) -> RecordField | None:
        """Return the field called ``name``, or ``None``."""
        for item in self.fields:
            if item.name == name:
                return item
        return None


@dataclass
class RecordRegistry:
    """Collect the user classes a translation unit lowers as records.

    Attributes:
        _types: Class name -> record, in declaration order.
    """

    _types: dict[str, RecordType] = field(default_factory=dict)

    # -- collection ------------------------------------------------------

    def declare(self, record: RecordType) -> str:
        """Record ``record`` (declaring a known class again replaces it)."""
        self._types[record.name] = record
        return record.struct

    def holds(self, type_: VerityType) -> bool:
        """``True`` when ``type_`` names a record this unit declares."""
        return not type_.args and type_.name in self._types

    def record(self, type_: VerityType) -> RecordType:
        """Return the record ``type_`` names; raise when it is not one."""
        found = self._types.get(type_.name) if not type_.args else None
        if found is None:
            raise NativeError(f"{type_} is not a native record")
        return found

    @property
    def types(self) -> tuple[RecordType, ...]:
        """Every declared record, in declaration order."""
        return tuple(self._types.values())

    def __len__(self) -> int:
        return len(self._types)

    def __iter__(self):
        return iter(self._types.values())

    def __contains__(self, type_: VerityType) -> bool:
        return self.holds(type_)

    # -- emission --------------------------------------------------------

    def handles(self) -> str:
        """Return every handle struct, which no other type depends on.

        A record value is one ``verity_int``, so these typedefs compile before the
        containers and unions a record's *fields* may use, which is what makes
        two records that mention each other typedef correctly.
        """
        return "\n\n".join(_record_handle(record) for record in self._types.values())

    def prototypes(self, names: Iterable[str]) -> str:
        """Return the forward declarations a container of records calls.

        A container of instances is declared *before* the records themselves --
        a record's fields may be containers, so the containers have to come
        first -- while its item helpers call ``verity_Point_equal`` and
        ``verity_Point_text``.  Declaring those two here is what lets the container
        compile ahead of the definitions it calls.

        Args:
            names: The records some container in the unit holds as items.
        """
        blocks = [
            _record_prototype(self._types[name])
            for name in names
            if name in self._types
        ]
        return "\n".join(blocks)

    def definitions(self, spell: Callable[[VerityType], str] | None = None) -> str:
        """Return the field struct plus accessors for every declared record.

        Args:
            spell: The C spelling of a field type.  The unit's
                :class:`TypeRegistry` supplies it, so a field may be a list, a
                dict or a tagged union; it defaults to the scalar spelling.
        """
        spelling = c_name if spell is None else spell
        blocks = [
            _record_definition(record, spelling) for record in self._types.values()
        ]
        return "\n\n".join(blocks)


def _record_handle(record: RecordType) -> str:
    """Return the ``typedef struct`` naming one record."""
    return "\n".join(
        [
            f"/* class {record.name} */",
            f"typedef struct {record.struct} {{",
            "    verity_int handle;           /* 1-based index into the record table */",
            f"}} {record.struct};",
        ]
    )


def _record_prototype(record: RecordType) -> str:
    """Return the forward declarations of one record's item helpers.

    ``_equal`` and ``_text`` are the two functions a container of instances
    calls, so a unit that holds instances in a list, a tuple or a dict declares
    them beside the handle struct -- before the containers that use them.
    """
    return "\n".join(
        [
            (
                f"static inline verity_bool {record.struct}_equal({record.struct} left,"
                f" {record.struct} right);"
            ),
            f"static inline verity_str {record.struct}_text({record.struct} value);",
        ]
    )


def _record_definition(record: RecordType, spell: Callable[[VerityType], str]) -> str:
    """Return the field struct and the inline accessors for one record."""
    blocks = [_record_fields(record, spell), _record_new(record)]
    blocks.append(_record_unset(record))
    for item in record.fields:
        spelling = spell(item.type)
        blocks.append(_record_get(record, item, spelling))
        blocks.append(_record_set(record, item, spelling))
    blocks.append(_record_equal(record))
    blocks.append(_record_text(record))
    return "\n\n".join(blocks)


def _record_fields(record: RecordType, spell: Callable[[VerityType], str]) -> str:
    """Return the ``typedef struct`` holding the fields of one record."""
    lines = [f"/* {record.name} fields */", f"typedef struct {record.data} {{"]
    if record.fields:
        for item in record.fields:
            lines.append(f"    unsigned char verity__set_{item.name};")
            lines.append(f"    {spell(item.type)} {item.name};")
    else:
        lines.append("    unsigned char verity__pad;   /* a C struct cannot be empty */")
    lines.append(f"}} {record.data};")
    return "\n".join(lines)


def _record_new(record: RecordType) -> str:
    """Return the allocator for one record, which also applies its defaults."""
    lines = [
        f"static inline {record.struct} {record.struct}_new(void) {{",
        f"    {record.struct} result;",
    ]
    defaults = [item for item in record.fields if item.default is not None]
    if defaults:
        lines.append(f"    {record.data} *fields;")
    lines.append(f"    result.handle = verity__record_new(sizeof({record.data}));")
    if defaults:
        lines.append(
            f"    fields = ({record.data} *)verity__record_bytes(result.handle,"
            f" sizeof({record.data}));"
        )
        for item in defaults:
            lines.append(f"    fields->{item.name} = {item.default};")
            lines.append(f"    fields->verity__set_{item.name} = 1u;")
    lines.extend(["    return result;", "}"])
    return "\n".join(lines)


def _record_unset(record: RecordType) -> str:
    """Return the dead handle naming a record that was declared but not bound."""
    return "\n".join(
        [
            f"static inline {record.struct} {record.struct}_unset(void) {{",
            f"    {record.struct} result;",
            "    result.handle = 0;",
            "    return result;",
            "}",
        ]
    )


def _record_guard(record: RecordType, handle: str) -> str:
    """Return the liveness line an accessor that reads no field starts with."""
    return f"    (void)verity__record_bytes({handle}, sizeof({record.data}));"


def _record_fields_of(record: RecordType, handle: str = "value") -> str:
    """Return the ``verity__Point_data *fields`` line a field accessor starts with."""
    return (
        f"    {record.data} *fields = ({record.data} *)verity__record_bytes("
        f"{handle}.handle, sizeof({record.data}));"
    )


def _record_get(record: RecordType, item: RecordField, spelling: str) -> str:
    """Return the trapping read accessor for one field."""
    name = f"{record.struct}_get_{item.name}"
    header = f"static inline {spelling} {name}({record.struct} value) {{"
    trap = (
        '        verity_trap("attribute '
        + "'"
        + item.name
        + "'"
        + " of "
        + record.name
        + ' is not set", NULL, 0);'
    )
    return "\n".join(
        [
            header,
            _record_fields_of(record),
            f"    if (!fields->verity__set_{item.name}) {{",
            trap,
            "    }",
            f"    return fields->{item.name};",
            "}",
        ]
    )


def _record_set(record: RecordType, item: RecordField, spelling: str) -> str:
    """Return the write accessor for one field."""
    name = f"{record.struct}_set_{item.name}"
    header = f"static inline void {name}({record.struct} value, {spelling} item) {{"
    return "\n".join(
        [
            header,
            _record_fields_of(record),
            f"    fields->{item.name} = item;",
            f"    fields->verity__set_{item.name} = 1u;",
            "}",
        ]
    )


def _record_equal(record: RecordType) -> str:
    """Return the identity comparison for one record type.

    Two instances are equal when they are the same object, which is what
    ``==`` means on the VM; the handle is unique per allocation, so comparing
    handles is exactly that.  Both handles are resolved first, so comparing an
    unbound record traps instead of matching another unbound record.
    """
    name = f"{record.struct}_equal"
    header = (
        f"static inline verity_bool {name}({record.struct} left,"
        f" {record.struct} right) {{"
    )
    return "\n".join(
        [
            header,
            _record_guard(record, "left.handle"),
            _record_guard(record, "right.handle"),
            "    return left.handle == right.handle;",
            "}",
        ]
    )


def _record_text(record: RecordType) -> str:
    """Return the rendering the VM's ``repr`` gives an instance."""
    name = f"{record.struct}_text"
    header = f"static inline verity_str {name}({record.struct} value) {{"
    return "\n".join(
        [
            header,
            _record_guard(record, "value.handle"),
            f'    return "<{record.name} object>";',
            "}",
        ]
    )


# ---------------------------------------------------------------------------
# The type environment of one translation unit
# ---------------------------------------------------------------------------


@dataclass
class TypeRegistry:
    """Every C type one generated unit declares.

    ``definitions()`` emits the registered types in dependency order, so the
    generated block compiles top to bottom: a container item (``list[list[int]]``
    stores ``verity_list_int`` handles) and a union payload (``Option[list[int]]``)
    are declared before the type that spells them.  Records follow all of them:
    their handle structs come first of all (:meth:`handles`), because they are
    one integer each, so a record's *fields* may be of any type -- including
    another record -- and the field structs are emitted once every other type is
    complete.

    Attributes:
        adts: The tagged unions, in registration order.
        lists: The ``list[T]`` instantiations, in registration order.
        tuples: The ``tuple[T, ...]`` instantiations, in registration order.
        dicts: The ``dict[str, V]`` instantiations, in registration order.
        records: The user classes, in declaration order.
    """

    adts: AdtRegistry = field(default_factory=AdtRegistry)
    lists: ListRegistry = field(default_factory=ListRegistry)
    tuples: TupleRegistry = field(default_factory=TupleRegistry)
    dicts: DictRegistry = field(default_factory=DictRegistry)
    records: RecordRegistry = field(default_factory=RecordRegistry)

    def __post_init__(self) -> None:
        """Point every container registry back at the unit it belongs to."""
        for registry in (self.lists, self.tuples, self.dicts):
            registry.unit = self

    def register(self, type_: VerityType) -> str:
        """Record ``type_`` (a container or a tagged union) and return its name."""
        if not _is_compound(type_):
            return c_name(type_)
        if type_.name == "list":
            return self.lists.register(type_)
        if type_.name == "tuple":
            return self.tuples.register(type_)
        if type_.name == "dict":
            return self.dicts.register(type_)
        for argument in type_.args:
            # A union payload that is a container is declared like any other
            # container the unit mentions, so `Option[list[Point]]` puts the
            # list -- and the record prototype it needs -- before the union.
            if _is_compound(argument):
                self.register(argument)
        return self.adts.register(type_, self.records)

    def __len__(self) -> int:
        """How many types the unit declares."""
        return (
            len(self.lists)
            + len(self.tuples)
            + len(self.dicts)
            + len(self.adts)
            + len(self.records)
        )

    def handles(self) -> str:
        """Return the record handle structs, which precede every other type.

        A container of instances also needs the two record helpers it calls, so
        those are declared here as well: the containers themselves are emitted
        before the records, because a record's fields may be containers.
        """
        blocks = [
            self.records.handles(),
            self.records.prototypes(self._container_records()),
        ]
        return "\n\n".join(block for block in blocks if block)

    def _container_records(self) -> tuple[str, ...]:
        """Return the names of the records a container in the unit holds."""
        names: set[str] = set()

        def visit(type_: VerityType) -> None:
            if self.records.holds(type_):
                names.add(type_.name)
                return
            for argument in type_.args:
                visit(argument)

        for registry in (self.lists, self.tuples, self.dicts):
            for type_ in registry:
                visit(type_)
        return tuple(sorted(names))

    def definitions(self) -> str:
        """Return the C spelling block for every registered type."""
        ordered: list[VerityType] = []
        seen: set[str] = set()

        def visit(type_: VerityType) -> None:
            if not _is_compound(type_) or mangle(type_) in seen:
                return
            seen.add(mangle(type_))
            for argument in type_.args:
                visit(argument)
            ordered.append(type_)

        for registry in (self.lists, self.tuples, self.dicts, self.adts):
            for type_ in registry:
                visit(type_)
        blocks = [self._definition(type_) for type_ in ordered]
        blocks.append(self.records.definitions(lambda type_: ctype(type_, self)))
        return "\n\n".join(block for block in blocks if block)

    def _definition(self, type_: VerityType) -> str:
        """Return the C block defining one registered container or union."""
        if type_.name == "list":
            return _list_definition(type_, self.records)
        if type_.name == "tuple":
            return _tuple_definition(type_, self.records)
        if type_.name == "dict":
            return _dict_definition(type_, self.records)
        if type_.is_adt:
            return self.adts.definition(type_)
        return ""


# ---------------------------------------------------------------------------
# C fragments
# ---------------------------------------------------------------------------


def _union_payload(type_: VerityType) -> str:
    """Return the C spelling of one union payload.

    A scalar is the runtime typedef (``int`` -> ``verity_int``), and everything else
    is the ``verity_``-prefixed mangled name: a container the unit has already
    declared, or a record, whose handle struct the unit emits before every union.
    """
    if type_.name in SCALAR_CTYPES and not type_.args:
        return SCALAR_CTYPES[type_.name]
    return f"verity_{mangle(type_)}"


def _typedef(type_: VerityType, name: str, members: list[tuple[str, str]]) -> str:
    """Return the ``typedef struct`` for one tagged union."""
    lines = [f"/* {type_} */", f"typedef struct {name} {{", "    verity_tag tag;",
             "    union {"]
    for member, spelling in members:
        lines.append(f"        {spelling} {member};")
    lines.extend(["    } as;", f"}} {name};"])
    return "\n".join(lines)


def _constructor(
    name: str, member: str, spelling: str, tag: str, function: str
) -> str:
    """Return the inline constructor for one variant."""
    return "\n".join(
        [
            f"static inline {name} {function}({spelling} value) {{",
            f"    {name} result;",
            "    memset(&result, 0, sizeof result);",
            f"    result.tag = {tag};",
            f"    result.as.{member} = value;",
            "    return result;",
            "}",
        ]
    )


def _nothing(name: str, function: str) -> str:
    """Return the ``Nothing`` constructor of an ``Option`` struct."""
    return "\n".join(
        [
            f"static inline {name} {function}(void) {{",
            f"    {name} result;",
            "    memset(&result, 0, sizeof result);",
            "    result.tag = VRT_OPTION_NOTHING;",
            "    return result;",
            "}",
        ]
    )


def _zero_option(name: str, function: str, nothing: str) -> str:
    """Return the zero value of an ``Option`` struct (``Nothing``)."""
    return "\n".join(
        [f"static inline {name} {function}(void) {{", f"    return {nothing}();", "}"]
    )


def _zero_result(name: str, function: str) -> str:
    """Return the zero value of a ``Result`` struct (tag ``0`` is ``Ok``)."""
    return "\n".join(
        [
            f"static inline {name} {function}(void) {{",
            f"    {name} result;",
            "    memset(&result, 0, sizeof result);",
            "    return result;",
            "}",
        ]
    )


def _predicate(name: str, tag: str, function: str) -> str:
    """Return an inline variant test (``is_some``, ``is_ok``, ...)."""
    return "\n".join(
        [
            f"static inline verity_bool {function}({name} value) {{",
            f"    return (verity_bool)(value.tag == {tag});",
            "}",
        ]
    )


def _accessor(
    name: str, spelling: str, member: str, tag: str, message: str, function: str
) -> str:
    """Return an inline accessor that traps when the variant does not match."""
    return "\n".join(
        [
            f"static inline {spelling} {function}({name} value) {{",
            f'    VRT_REQUIRE(value.tag == {tag}, "{message}");',
            f"    return value.as.{member};",
            "}",
        ]
    )


def _unwrap_or(
    name: str, spelling: str, member: str, tag: str, function: str
) -> str:
    """Return an inline ``unwrap_or`` that never traps."""
    return "\n".join(
        [
            (
                f"static inline {spelling} {function}({name} value, "
                f"{spelling} fallback) {{"
            ),
            f"    return value.tag == {tag} ? value.as.{member} : fallback;",
            "}",
        ]
    )

