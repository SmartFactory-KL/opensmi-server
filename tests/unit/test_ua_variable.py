# SPDX-FileCopyrightText: 2026 OpenSMI Contributors
#
# SPDX-License-Identifier: MIT

from enum import Enum, IntEnum
from pathlib import PurePosixPath
from typing import Final

import pytest
from asyncua import ua
from asyncua.common.node import Node
from opensmi.core.base_server import BaseServer
from opensmi.core.errors import OutOfRangeError
from typing_extensions import override

from opensmi.server import UaObject, UaVariable
from opensmi.server.ua_object import UaObjectDefinition


class MockServer(BaseServer[UaObject]):
    pass


class TestEnum(IntEnum):
    __test__ = False
    ZERO = 0
    ONE = 1
    TWO = 2


class DummyParent(UaObject):
    @override
    async def _get_definition(self) -> UaObjectDefinition:
        raise NotImplementedError

    @property
    @override
    def path(self) -> PurePosixPath:
        return PurePosixPath("/")


DUMMY_PARENT: Final[DummyParent] = DummyParent()


class DummyUaObject(UaObject):
    @override
    async def _get_definition(self) -> UaObjectDefinition:
        return UaObjectDefinition(object_type=ua.NodeId())


@pytest.mark.parametrize(
    ("initial_value", "expected_type", "expected_ua_variant_type"),
    [
        (0, int, ua.VariantType.Int64),
        (1.5, float, ua.VariantType.Double),
        ("hello", str, ua.VariantType.String),
        (True, bool, ua.VariantType.Boolean),
        ([1, 2, 3], list, ua.VariantType.Int64),
        (TestEnum.ONE, TestEnum, ua.VariantType.Int32),
    ],
)
def test_types_simple(initial_value, expected_type, expected_ua_variant_type):
    var = UaVariable(initial_value)

    assert var._initial_value_type == expected_type
    assert var.initial_value == initial_value

    assert var._initial_value.Value == initial_value
    assert var._initial_value.VariantType == expected_ua_variant_type


def test_type_ua_object():
    server = MockServer()
    dummy = DummyUaObject()
    dummy.server = server  # pyright: ignore[reportAttributeAccessIssue]
    dummy.ua_node = Node(
        session=None,  # pyright: ignore[reportArgumentType]
        nodeid=ua.NodeId(NamespaceIndex=ua.Int16(1), Identifier=ua.Int32(1)),
    )
    server.register_ua_object(dummy)

    var = UaVariable(dummy)
    var.server = server  # pyright: ignore[reportAttributeAccessIssue]

    assert var._initial_value_type == UaObject
    assert var.initial_value == dummy  # looks internal nodeid up in server

    assert var._initial_value.VariantType == ua.VariantType.NodeId
    assert var._initial_value.Value.nodeid == dummy.ua_node.nodeid


def test_types_invalid_enum() -> None:
    class InvalidEnum(Enum):  # not IntEnum
        ONE = 1
        TWO = 2

    with pytest.raises(TypeError):
        UaVariable(InvalidEnum.ONE)


# ---------------------------------------------------------------------------
# check_range
# ---------------------------------------------------------------------------


def test_check_range_no_range_always_true() -> None:
    var = UaVariable(1.5)
    assert var.check_range(0) is True
    assert var.check_range(1_000_000) is True


def test_check_range_within_and_outside_bounds() -> None:
    var = UaVariable(5.0, range=(0.0, 10.0))
    assert var.check_range(0.0) is True
    assert var.check_range(10.0) is True
    assert var.check_range(5.0) is True
    assert var.check_range(-0.1) is False
    assert var.check_range(10.1) is False


def test_check_range_unwraps_ua_variant() -> None:
    var = UaVariable(5.0, range=(0.0, 10.0))
    assert var.check_range(ua.Variant(Value=3.0)) is True
    assert var.check_range(ua.Variant(Value=30.0)) is False


# ---------------------------------------------------------------------------
# initial_value getter/setter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("initial_value", "new_value"),
    [
        (0, 5),
        (1.5, 9.5),
        ("hello", "world"),
        (True, False),
        (TestEnum.ONE, TestEnum.TWO),
    ],
)
def test_initial_value_getter_and_setter(initial_value, new_value) -> None:
    var = UaVariable(initial_value=initial_value)
    assert var.initial_value == initial_value

    var.initial_value = new_value
    assert var.initial_value == new_value
    assert var._initial_value.Value == new_value


@pytest.mark.parametrize(
    ("initial_value", "new_value"),
    [
        (0, 5),
        (1.5, 9.5),
        ("hello", "world"),
        (TestEnum.ONE, TestEnum.TWO),
    ],
)
def test_initial_value_setter_ua_variant(initial_value, new_value) -> None:
    var = UaVariable(initial_value)
    assert var.initial_value == initial_value
    var.initial_value = ua.Variant(Value=new_value)
    assert var.initial_value == new_value


@pytest.mark.parametrize("new_value", [6, ua.Variant(6, ua.VariantType.Int32)], ids=["plain int", "variant"])
def test_a_new_initial_value_keeps_the_variant_type_of_the_node(new_value) -> None:
    var = UaVariable(ua.Variant(5, ua.VariantType.Int32))
    var.initial_value = new_value
    assert var._initial_value.VariantType == ua.VariantType.Int32
    assert var.initial_value == 6


def test_a_new_initial_value_for_an_abstract_data_type_gets_the_variant_type_of_the_value() -> None:
    # as _init_existing_variables() creates a variable for an existing node with the DataType Number
    var = UaVariable(ua.Variant(1.5, ua.VariantType.Variant))
    var.initial_value = 2.5
    assert var._initial_value.VariantType == ua.VariantType.Double
    assert var.initial_value == 2.5


@pytest.mark.parametrize(
    ("initial_value", "wrong_type_value"),
    [
        (0, "not an int"),
        (1.5, "not a float"),
        ("hello", 123),
        (True, "not a bool"),
        (TestEnum.ONE, "not a enum"),
    ],
)
def test_initial_value_setter_rejects_wrong_type(initial_value, wrong_type_value) -> None:
    var = UaVariable(initial_value=initial_value)
    with pytest.raises(TypeError):
        var.initial_value = wrong_type_value

    with pytest.raises(TypeError):
        var.initial_value = ua.Variant(wrong_type_value)


# ---------------------------------------------------------------------------
# write_check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_write_check_none_rejected_for_non_str_non_optional() -> None:
    var = UaVariable(initial_value=1)
    with pytest.raises(OutOfRangeError):
        await var.write_check(None)


@pytest.mark.asyncio
async def test_write_check_none_allowed_for_str_type() -> None:
    var = UaVariable(initial_value="hello")
    await var.write_check(None)  # should not raise


@pytest.mark.asyncio
async def test_write_check_none_allowed_when_optional_ok() -> None:
    var = UaVariable(initial_value=1, optional_ok=True)
    await var.write_check(None)  # should not raise


@pytest.mark.asyncio
async def test_write_check_numeric_out_of_range() -> None:
    var = UaVariable(initial_value=5.0, range=(0.0, 10.0))
    with pytest.raises(OutOfRangeError):
        await var.write_check(11.0)
    await var.write_check(9.0)  # should not raise


@pytest.mark.asyncio
async def test_write_check_int_enum_invalid_value() -> None:
    var = UaVariable(initial_value=TestEnum.ONE)
    with pytest.raises(OutOfRangeError):
        await var.write_check(99)  # pyright: ignore[reportArgumentType]

    # should not raise
    await var.write_check(TestEnum.TWO.value)  # pyright: ignore[reportArgumentType]


@pytest.mark.asyncio
async def test_sync_write_check_callback() -> None:
    def callback(value: int | None) -> None:
        if value != 1:
            msg = "value != 1!"
            raise OutOfRangeError(msg)

    var = UaVariable(initial_value=0, write_check_callback=callback)
    await var.write_check(1)  # should not raise
    with pytest.raises(OutOfRangeError, match="value != 1!"):
        await var.write_check(2)  # should raise


@pytest.mark.asyncio
async def test_lambda_write_check_callback() -> None:
    var = UaVariable(initial_value=0, write_check_callback=lambda x: x == 1)
    await var.write_check(1)  # should not raise
    with pytest.raises(OutOfRangeError, match="write_check_callback returned False"):
        await var.write_check(2)  # should raise


@pytest.mark.asyncio
async def test_async_write_check_callback() -> None:
    async def callback(value: int | None) -> None:
        if value != 1:
            msg = "value != 1!"
            raise OutOfRangeError(msg)

    var = UaVariable(initial_value=0, write_check_callback=callback)
    await var.write_check(1)  # should not raise
    with pytest.raises(OutOfRangeError, match="value != 1!"):
        await var.write_check(2)  # should raise
