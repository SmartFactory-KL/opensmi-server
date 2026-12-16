# SPDX-FileCopyrightText: 2026 OpenSMI Contributors
#
# SPDX-License-Identifier: MIT

"""Structure DataTypes defined as dataclasses, for companion specifications without a nodeset.

A dataclass is the definition. `Server.ensure_structure` creates the DataType, its Default Binary encoding and
its ``DataTypeDefinition``, and teaches asyncua the class, so instances can be stored in a variable, written to
it and read from it like any other value::

    @dataclass
    class Point:
        x: float = 0.0
        y: float = 0.0


    data_type = await server.ensure_structure(Point)
    position = UaVariable(Point(), name="Position", ua_data_type=data_type)

A `UaVariable` whose initial value is such a dataclass instance, or a list of them, does this itself, in
namespace 1 like enums. For an empty list, pass the class as ``variable_type``. If the DataType already exists
(from an imported nodeset, or created elsewhere), `Server.register_structure` binds a class to it without
creating anything. A client needs no class of its own: ``Client.load_data_type_definitions()`` builds one from
the ``DataTypeDefinition``.

**Field types.** Annotate fields with plain Python types, which stand for ``float``: Double, ``int``: Int64
(like a plain int in a `UaVariable`), ``str``: String, ``bool``: Boolean and ``bytes``: ByteString. Where a
field needs another OPC UA type, use the classes of ``asyncua.ua``: ``SByte``, ``Byte``, ``Int16``, ``UInt16``,
``Int32``, ``UInt32``, ``UInt64``, ``Float`` and the like. A field may also be another dataclass (created
first, automatically by ``ensure_structure``) or a ``list`` of any of these for a one-dimensional array.
Anything else is refused with a `TypeError` that names the field. Because asyncua encodes by the annotations of
the class and knows only its own types, registering a class replaces its plain annotations by the ``ua``
classes, in place. This changes the class for everybody who uses it.

**Names.** The NodeIds are strings derived from the class name (``<name>`` and ``<name>.DefaultBinary``), so
they do not depend on the order of registration. A different class under a name that is taken in the same
namespace is refused with `TypeConflictError` before any node is created, even if its fields are the same: asyncua
decodes each encoding into exactly one class, so a second class would take the values of the first.

**One DataType per class.** A class has one DataType per server, because asyncua encodes a class with exactly one
encoding. Asking again for a class that has one, or nesting it in another, gives back that DataType, the bound
one included, and creates nothing. Asking for it in another namespace, binding it to another DataType, or binding
another class to its DataType, is refused with `TypeConflictError`.

**Writes.** asyncua stores any ExtensionObject in a variable regardless of the variable's DataType and does not check
its fields, so a structure variable checks every write itself, also one from server code. A value that is not an
instance of its class (or, for a list, not a list or tuple of them) is refused with ``BadTypeMismatch``, and so is
a field of another type, also in a nested structure or in a list: a ``float`` field takes any real number, also an
``int``, which is stored as it is; an integer field takes any integer; a ``bool`` is no number here; a ``str``
field also takes ``None``; a list field takes a one-dimensional list or tuple. A number that does not fit the OPC
UA type of its field, e.g. 70000 in a ``UInt16`` field, is refused with ``BadOutOfRange``. A ``write_check_callback``
of the variable runs after this check, never instead of it, so it can rely on the types. ``None`` passes the check
if the variable is ``optional_ok``, but a complex variable refuses it (see `UaVariable`).

**Binding.** ``register_structure`` compares the class with the DataTypeDefinition of the existing DataType and
refuses a class whose fields differ in name, order, type or array-ness with `TypeConflictError`.

**Trust.** Beyond these checks, nothing is verified. A variable with an explicit ``ua_data_type`` needs its class
registered or bound with that DataType, and only the first element of a list decides the class of a variable. Get
these wrong and encoding fails; use them only if you know what you are doing.

**One process.** asyncua keeps its table of structure classes per process, keyed by NodeId. This is acceptable
here because one `Server` per process is the normal case; two Servers in one process must not give different
classes the same name in one namespace.

Everything is reached through `Server` and `UaVariable`; the contents of this module are private.
`TypeConflictError` lives in `opensmi.server.errors`.
"""

import dataclasses
import functools
import numbers
import struct
import types
import typing
from collections.abc import Sequence
from enum import Enum
from typing import TYPE_CHECKING, Final, NamedTuple

from asyncua import ua
from asyncua.common.manage_nodes import create_encoding
from asyncua.common.ua_utils import data_type_to_variant_type
from asyncua.ua.object_ids import ObjectIds
from asyncua.ua.status_codes import StatusCodes

from opensmi.server.data_types import _name_taken, _type_node_id, _TypeRegistry
from opensmi.server.errors import TypeConflictError

__all__: list[str] = []  # everything here is private; use Server and UaVariable

if TYPE_CHECKING:
    from asyncua.server.server import Server

_STRUCTURE: Final = ua.NodeId(ua.Int32(ObjectIds.Structure), ua.Int16(0))
_DATA_TYPE_ENCODING_TYPE: Final = ua.NodeId(ua.Int32(ObjectIds.DataTypeEncodingType), ua.Int16(0))
_HAS_TYPE_DEFINITION: Final = ua.NodeId(ua.Int32(ObjectIds.HasTypeDefinition), ua.Int16(0))
_ENCODING_SUFFIX: Final = ".DefaultBinary"
_ENCODING_NAME: Final = "Default Binary"

_SCALARS: Final[dict[object, ua.VariantType]] = {
    getattr(ua, name): ua.VariantType[name]
    for name in (
        "Boolean",
        "SByte",
        "Byte",
        "Int16",
        "UInt16",
        "Int32",
        "UInt32",
        "Int64",
        "UInt64",
        "Float",
        "Double",
        "String",
        "ByteString",
    )
}
"""The asyncua class of each supported built-in type, and the VariantType that names it."""

_PLAIN: Final[dict[object, type]] = {
    float: ua.Double,
    int: ua.Int64,  # what UaVariable and asyncua make of a plain int
    str: ua.String,
    bool: ua.Boolean,
    bytes: ua.ByteString,
}
"""Plain Python annotations and the ua class each stands for."""

_FORMATS: Final[dict[object, str]] = {
    ua.SByte: "b",
    ua.Byte: "B",
    ua.Int16: "h",
    ua.UInt16: "H",
    ua.Int32: "i",
    ua.UInt32: "I",
    ua.Int64: "q",
    ua.UInt64: "Q",
    ua.Float: "f",
    ua.Double: "d",
}
"""The ``struct`` format of each number type: packing a value in it checks that the value fits the OPC UA type."""


class _Field(NamedTuple):
    name: str
    element: type
    """A `_SCALARS` class, or a dataclass for a nested structure."""
    array: bool

    @property
    def variant_type(self) -> ua.VariantType:
        """The VariantType of the field, or of its elements: ``ExtensionObject`` for a nested structure."""
        return _SCALARS.get(self.element, ua.VariantType.ExtensionObject)


def _fields(cls: type) -> list[_Field]:
    return list(_cached_fields(cls))


@functools.cache
def _cached_fields(cls: type) -> tuple[_Field, ...]:
    # resolved once per class: typing.get_type_hints is slow, and the check of a structure value runs on every write
    if not (isinstance(cls, type) and dataclasses.is_dataclass(cls)):
        msg = f"{cls!r} is not a dataclass"
        raise TypeError(msg)
    hints = typing.get_type_hints(cls)
    return tuple(_Field(each.name, *_element(cls, each.name, hints[each.name])) for each in dataclasses.fields(cls))


def _use_ua_annotations(cls: type, fields: list[_Field]) -> None:
    # asyncua encodes by the annotations of the class, and it only knows its own types: float would not encode
    for each in fields:
        cls.__annotations__[each.name] = list[each.element] if each.array else each.element


def _element(cls: type, name: str, hint: object) -> tuple[type, bool]:
    array = typing.get_origin(hint) is list
    if array:
        (hint,) = typing.get_args(hint)
    if hint in _PLAIN:
        hint = _PLAIN[hint]
    if isinstance(hint, type) and (hint in _SCALARS or _is_user_dataclass(hint)):
        return hint, array
    where = f"field {name!r} of {cls.__name__}"
    if typing.get_origin(hint) in (typing.Union, types.UnionType):
        msg = f"{where} is annotated {hint!r}: Optional fields are not supported"
    else:
        msg = f"{where} is annotated {hint!r}, which is not a ua scalar, a dataclass or a list of one of them"
    raise TypeError(msg)


def _is_user_dataclass(hint: type) -> bool:
    # asyncua's own types (NodeId, Variant, ...) are dataclasses too, and are not structures to register
    return dataclasses.is_dataclass(hint) and not hint.__module__.startswith("asyncua")


def _structure_class(value: object, variable_type: object = None) -> type | None:
    """Return the dataclass of a value, or of the first element of a list, or ``None`` if it is not a structure.

    Only the first element decides, the others are not looked at. An empty list has no element, so its class is
    ``variable_type``, if that is a dataclass.
    """
    if isinstance(value, list):
        if value:
            value = value[0]
        elif isinstance(variable_type, type) and _is_user_dataclass(variable_type):
            return variable_type
    cls = type(value)
    return cls if _is_user_dataclass(cls) and not issubclass(cls, Enum) else None


def _collect(cls: type, found: dict[str, tuple[type, list[_Field]]], known: dict[type, ua.NodeId]) -> None:
    """Add the structures ``cls`` needs to ``found``, nested ones first and ``cls`` itself last.

    A nested class in ``known`` already has its DataType and is not collected.
    """
    seen = found.get(cls.__name__)
    if seen is not None:
        if seen[0] is not cls:
            raise _name_taken(cls.__name__, seen[0], cls)
        return
    fields = _fields(cls)
    for each in fields:
        if each.element not in _SCALARS and each.element not in known:
            _collect(each.element, found, known)
    found[cls.__name__] = (cls, fields)


async def _ensure_structure(
    registry: _TypeRegistry, server: "Server", cls: type, namespace_index: int | None = None
) -> ua.NodeId:
    """Create the DataType of a dataclass on a server, and of the dataclasses it nests, unless they exist.

    This is `Server.ensure_structure`, see there.
    """
    async with registry.lock:
        if (known := registry.by_class.get(cls)) is not None:
            if namespace_index is not None and known.NamespaceIndex != namespace_index:
                msg = (
                    f"{cls.__name__} already has the DataType {known.to_string()}, "
                    f"so it cannot get one in namespace {namespace_index}"
                )
                raise TypeConflictError(msg)
            return known
        namespace_index = 1 if namespace_index is None else namespace_index
        found: dict[str, tuple[type, list[_Field]]] = {}
        _collect(cls, found, registry.by_class)
        for name, (each, _) in found.items():
            registry.check_name(namespace_index, name, each)
        # only now that nothing was refused may the annotations of the classes change
        for each, fields in found.values():
            _use_ua_annotations(each, fields)
        for name, (each, fields) in found.items():
            await _create(server, namespace_index, name, fields, registry.by_class)
            registry.by_name[namespace_index, name] = each
            ua.register_extension_object(
                name,
                _type_node_id(name + _ENCODING_SUFFIX, namespace_index),
                each,
                _type_node_id(name, namespace_index),
            )
            registry.by_class[each] = _type_node_id(name, namespace_index)
        return registry.by_class[cls]


async def _register_structure(
    registry: _TypeRegistry, server: "Server", cls: type, ua_data_type: ua.NodeId, *, overwrite: bool = False
) -> None:
    """Bind a dataclass to a DataType that exists. This is `Server.register_structure`, see there."""
    fields = _fields(cls)
    encoding_id = None
    for reference in await server.get_node(ua_data_type).get_references(
        refs=ObjectIds.HasEncoding, direction=ua.BrowseDirection.Forward
    ):
        if (await server.get_node(reference.NodeId).read_browse_name()).Name == _ENCODING_NAME:
            encoding_id = reference.NodeId
            break
    if encoding_id is None:
        msg = f"the DataType {ua_data_type.to_string()} has no {_ENCODING_NAME!r} encoding"
        raise ValueError(msg)
    definition = await _read_definition(server, ua_data_type)
    browse_name = await server.get_node(ua_data_type).read_browse_name()
    async with registry.lock:
        known = registry.by_class.get(cls)
        if known is not None and known != ua_data_type and not overwrite:
            msg = (
                f"{cls.__name__} already has the DataType {known.to_string()}, not {ua_data_type.to_string()}; "
                "pass overwrite=True to bind it to the other one"
            )
            raise TypeConflictError(msg)
        for other, data_type in registry.by_class.items():
            if data_type == ua_data_type and other is not cls:
                msg = (
                    f"the DataType {ua_data_type.to_string()} already belongs to {other.__module__}."
                    f"{other.__qualname__}, so {cls.__module__}.{cls.__qualname__} cannot be bound to it"
                )
                raise TypeConflictError(msg)
        registry.check_name(browse_name.NamespaceIndex, browse_name.Name, cls)
        await _require_matching_definition(server, registry, cls, fields, ua_data_type, definition)
        if known is not None and known != ua_data_type:  # overwrite: the class gives up its old type name
            for key in [key for key, owner in registry.by_name.items() if owner is cls]:
                del registry.by_name[key]
        _use_ua_annotations(cls, fields)
        ua.register_extension_object(cls.__name__, encoding_id, cls, ua_data_type)
        registry.by_class[cls] = ua_data_type
        registry.by_name[browse_name.NamespaceIndex, browse_name.Name] = cls


async def _read_definition(server: "Server", ua_data_type: ua.NodeId) -> ua.StructureDefinition:
    """Return the definition of a plain structure DataType, or refuse a DataType that has none or is another kind."""
    where = f"the DataType {ua_data_type.to_string()}"
    try:
        definition = await server.get_node(ua_data_type).read_data_type_definition()
    except ua.UaStatusCodeError as error:
        msg = f"{where} has no DataTypeDefinition to check the class against"
        raise ValueError(msg) from error
    if not isinstance(definition, ua.StructureDefinition):
        msg = f"{where} is not a structure"
        raise ValueError(msg)  # noqa: TRY004  # a DataType of the wrong kind, not a wrong Python type
    if definition.StructureType != ua.StructureType.Structure:
        msg = f"{where} is a {definition.StructureType.name}, only plain structures are supported"
        raise ValueError(msg)
    return definition


async def _require_matching_definition(
    server: "Server",
    registry: _TypeRegistry,
    cls: type,
    fields: list[_Field],
    ua_data_type: ua.NodeId,
    definition: ua.StructureDefinition,
) -> None:
    """Refuse a class whose fields differ from the definition in name, order, type or array-ness.

    A built-in field matches every DataType that encodes like it (``Duration`` for ``ua.Double``, an enumeration for
    ``ua.Int32``). A nested dataclass must already have exactly the DataType of the field.
    """
    where = f"{cls.__name__} does not match the DataType {ua_data_type.to_string()}"
    wanted, published = [each.name for each in fields], [each.Name for each in definition.Fields]
    if wanted != published:
        msg = f"{where}: the class has the fields {wanted}, the DataType {published}"
        raise TypeConflictError(msg)
    for each, field in zip(fields, definition.Fields, strict=True):
        array = field.ValueRank == ua.ValueRank.OneDimension
        if field.ValueRank not in (ua.ValueRank.Scalar, ua.ValueRank.OneDimension) or array != each.array:
            msg = f"{where}: field {each.name!r} has the ValueRank {field.ValueRank}"
            raise TypeConflictError(msg)
        if each.element in _SCALARS:
            published_type = await data_type_to_variant_type(server.get_node(field.DataType))
            if published_type != _SCALARS[each.element]:
                msg = f"{where}: field {each.name!r} is {each.element.__name__}, the DataType has {published_type.name}"
                raise TypeConflictError(msg)
            continue
        nested = registry.by_class.get(each.element)
        if nested is None:
            msg = (
                f"{where}: field {each.name!r} is the dataclass {each.element.__name__}, which has no DataType; "
                "bind it first"
            )
            raise TypeConflictError(msg)
        if nested != field.DataType:
            msg = (
                f"{where}: field {each.name!r} is {each.element.__name__} with the DataType {nested.to_string()}, "
                f"the DataType has {field.DataType.to_string()}"
            )
            raise TypeConflictError(msg)


async def _create(
    server: "Server", namespace_index: int, name: str, fields: list[_Field], known: dict[type, ua.NodeId]
) -> None:
    encoding_id = _type_node_id(name + _ENCODING_SUFFIX, namespace_index)
    definition = ua.StructureDefinition(
        DefaultEncodingId=encoding_id,
        BaseDataType=_STRUCTURE,
        # Plain structure: every field is present, so there are no optional fields and no encoding mask.
        Fields=[_ua_field(each, namespace_index, known) for each in fields],
    )
    node = await server.nodes.base_structure_type.add_data_type(
        _type_node_id(name, namespace_index), ua.QualifiedName(Name=name, NamespaceIndex=ua.Int16(namespace_index))
    )
    encoding = await create_encoding(
        node, encoding_id, ua.QualifiedName(Name=_ENCODING_NAME, NamespaceIndex=ua.Int16(0))
    )
    await encoding.add_reference(_DATA_TYPE_ENCODING_TYPE, _HAS_TYPE_DEFINITION)
    await node.write_data_type_definition(definition)


def _ua_field(each: _Field, namespace_index: int, known: dict[type, ua.NodeId]) -> ua.StructureField:
    if each.element in _SCALARS:
        datatype = ua.NodeId(ua.Int32(_SCALARS[each.element].value), ua.Int16(0))
    else:
        datatype = known.get(each.element) or _type_node_id(each.element.__name__, namespace_index)
    return ua.StructureField(
        Name=ua.String(each.name),
        DataType=datatype,
        ValueRank=ua.Int32(ua.ValueRank.OneDimension if each.array else ua.ValueRank.Scalar),
        ArrayDimensions=[ua.UInt32(0)] if each.array else [],  # 0: the length is not fixed
        # asyncua defaults to True; a plain structure has no mask to announce an optional field.
        IsOptional=False,
    )


def _check_structure_value(cls: type, value: object, *, array: bool) -> None:
    """Refuse a value that does not fit ``cls``, or with ``array`` a list or tuple of ``cls``, down to every field.

    The rules are in the module docstring, under **Writes**. asyncua stores any ExtensionObject in a variable
    regardless of the variable's DataType and does not check its fields, so `UaVariable` runs this on every write of
    a structure variable, before its own ``write_check_callback``.

    :raises ua.UaStatusCodeError: ``BadTypeMismatch`` if the value or a field has another type, ``BadOutOfRange`` if
        a number does not fit the OPC UA type of its field.
    """
    if not array:
        _check_instances(cls, (value,))
    elif isinstance(value, (list, tuple)):
        _check_instances(cls, value)
    else:
        raise ua.UaStatusCodeError(StatusCodes.BadTypeMismatch)


@functools.cache
def _checked_fields(cls: type) -> tuple[_Field, ...] | None:
    """Return the fields to check in a value of ``cls``, or ``None`` if a field has a type OpenSMI does not know.

    OpenSMI cannot create a DataType for such a class, e.g. one with a ``datetime`` field, but a list variable with an
    explicit ``ua_data_type`` may hold it, also nested in another class. A value of such a class is checked by its
    class only.
    """
    try:
        return _cached_fields(cls)
    except TypeError:
        return None


def _check_instances(cls: type, values: Sequence[object]) -> None:
    """Refuse ``values`` unless each is an instance of ``cls`` and every field has its type.

    Field by field, not value by value: the values of one field in all of ``values`` are checked together, like the
    values of a list field. For a long list of structures, this is far faster.
    """
    if not all(isinstance(each, cls) for each in values):
        raise ua.UaStatusCodeError(StatusCodes.BadTypeMismatch)
    fields = _checked_fields(cls)
    if fields is None:  # the class only, see _checked_fields
        return
    for each in fields:
        column = [getattr(value, each.name) for value in values]
        if each.array:
            if not all(isinstance(item, (list, tuple)) for item in column):
                raise ua.UaStatusCodeError(StatusCodes.BadTypeMismatch)
            # the elements of all the lists together; a single list as it is, without a copy
            column = column[0] if len(column) == 1 else [element for item in column for element in item]
        if each.element in _SCALARS:
            _check_scalars(each.element, column)
        else:  # a nested structure, or a list of them
            _check_instances(each.element, column)


def _check_scalars(element: type, values: Sequence[object]) -> None:
    """Refuse values that do not fit a field of the ua class ``element``.

    The values of a list are checked together, which is far faster than one by one: first each type that occurs,
    once, then the range of all numbers with one ``struct.pack``.
    """
    if not all(_fits(element, kind) for kind in {type(each) for each in values}):
        raise ua.UaStatusCodeError(StatusCodes.BadTypeMismatch)
    number_format = _FORMATS.get(element)
    if number_format is not None and values:
        try:
            struct.pack(f"<{len(values)}{number_format}", *values)
        except (struct.error, OverflowError):
            raise ua.UaStatusCodeError(StatusCodes.BadOutOfRange) from None


def _fits(element: type, kind: type) -> bool:
    """Whether a value of the class ``kind`` may be written to a field of the ua class ``element``."""
    if issubclass(kind, bool):  # an int to Python, but no number here
        return element is ua.Boolean
    if element in (ua.Float, ua.Double):
        return issubclass(kind, numbers.Real)  # numbers, not float and int: numpy numbers are fine too
    if element in _FORMATS:
        return issubclass(kind, numbers.Integral)
    if element is ua.String:
        return issubclass(kind, str) or kind is type(None)
    if element is ua.ByteString:
        return issubclass(kind, bytes)
    return False
