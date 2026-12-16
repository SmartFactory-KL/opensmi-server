# SPDX-FileCopyrightText: 2026 OpenSMI Contributors
#
# SPDX-License-Identifier: MIT

"""A user below the ``minimum_access_level`` of a variable, child or frame must not write it, even with the lock.

The machine keeps the default minimum access level 1, and so does its lock: ``planner`` (access level 5),
``orchestrator`` (10) and ``remote`` (15) take it with ``InitLock`` while nobody holds it. The written objects have
minimum access level 20, the access level of ``operator``. The docstrings of ``UaVariable``, ``UaObject`` and the
frames promise that an object's own minimum access level counts when a user writes it via OPC UA. With
``bypass_lock=True``, a user writes without the lock, but the object's own level still counts.

Control cases: a user at that level writes the variable and the frame, also a variable with ``bypass_lock=True``
without the lock, and the lock of another user keeps a user at that level from writing.
"""

from dataclasses import dataclass

import pytest
from asyncua import ua
from asyncua.client.client import Client
from opensmi.core.nodesets import DiNodeIds
from opensmi.core.rsl import Orientation, Pose, Position
from typing_extensions import override

from opensmi.server import BaseMachine, ParameterSet, UaVariable
from opensmi.server.mixins import ParameterSetMixin, SpatialObjectListMixin, SpatialObjectMixin
from opensmi.server.spatial_object import PositionFrame, SpatialObject

HIGH = 20
"""Minimum access level of the written objects, equal to the access level of the default user ``operator``."""

SEVEN = ua.Variant(7.0, ua.VariantType.Double)

MOVED = ua.ThreeDFrame(
    CartesianCoordinates=ua.ThreeDCartesianCoordinates(X=9.0, Y=9.0, Z=9.0),
    Orientation=ua.ThreeDOrientation(A=0.0, B=0.0, C=0.0),
)
"""A new pose for the frame."""


@dataclass
class Size:
    length: float = 0.0
    width: float = 0.0


class Parameters(ParameterSet):
    Setpoint = UaVariable(initial_value=1.0, writable=True, minimum_access_level=HIGH)
    """Minimum access level 20, e.g. a setpoint only the setup technician (``operator``) may change; needs the lock."""
    Part = UaVariable(initial_value=Size(100.0, 50.0), writable=True, minimum_access_level=HIGH)
    """Complex variable with minimum access level 20; its child variables inherit it."""


class _Identified(BaseMachine):
    @override
    async def _write_identification(self) -> None:
        await self.identification.SerialNumber.write("1")
        await self.identification.ProductInstanceUri.write("urn:example:1")
        await self.identification.Manufacturer.write(ua.LocalizedText("Example", "en"))


class LevelMachine(ParameterSetMixin[Parameters], _Identified):
    """Machine with the default minimum access level 1; its lock has 1 too."""


class BypassParameters(ParameterSet):
    Setpoint = UaVariable(initial_value=1.0, writable=True, minimum_access_level=HIGH, bypass_lock=True)
    """Minimum access level 20, writable without the lock."""
    Part = UaVariable(initial_value=Size(100.0, 50.0), writable=True, minimum_access_level=HIGH, bypass_lock=True)
    """Complex variable with minimum access level 20, writable without the lock; its child variables inherit both."""


class BypassMachine(ParameterSetMixin[BypassParameters], _Identified):
    """Machine with the default minimum access level 1 and variables with ``bypass_lock=True``."""


class FrameMachine(SpatialObjectMixin, SpatialObjectListMixin, _Identified):
    """Machine with the default minimum access level 1 and a PositionFrame with minimum access level 20."""

    @override
    async def _init(self) -> None:
        await super()._init()
        await self._init_spatial_object_list()
        await self._init_spatial_object(
            SpatialObject(
                position_frame=PositionFrame(
                    initial_pose=Pose(position=Position(x=1, y=2, z=3), orientation=Orientation(a=4, b=5, c=6)),
                    initial_base=self.spatial_object_list.world_frame,
                    minimum_access_level=HIGH,
                )
            )
        )


def url(server, user: str) -> str:
    return f"opc.tcp://{user}:{user}@localhost:{server.ua_server.bserver.port}"


async def status_of(operation) -> str:
    """The name of the status with which the server answers a write or a call."""
    try:
        await operation
    except ua.UaStatusCodeError as err:
        return ua.StatusCode(err.code).name
    return "Good"


async def take_the_lock(client: Client, machine: BaseMachine, user: str) -> None:
    """Call ``InitLock`` on the machine's lock; a failure ends the test with ``pytest.fail``."""
    lock = client.get_node(machine.lock.ua_node.nodeid)
    init_lock = f"{machine.server.ua_get_namespace_index(DiNodeIds)}:InitLock"
    status = await status_of(lock.call_method(init_lock, ua.Variant("test", ua.VariantType.String)))
    if status != "Good":
        pytest.fail(f"{user} did not get the lock: {status}")


@pytest.mark.parametrize("user", ["planner", "orchestrator", "remote"])
@pytest.mark.asyncio
async def test_a_lower_user_with_the_lock_cannot_write_a_variable(empty_server, user: str) -> None:
    machine = await empty_server.add_machine(LevelMachine())
    variable = machine.parameter_set.Setpoint
    before = await variable.read()

    async with Client(url(empty_server, user)) as client:
        await take_the_lock(client, machine, user)
        status = await status_of(client.get_node(variable.ua_node.nodeid).write_value(SEVEN))

    assert (status, await variable.read()) == ("BadUserAccessDenied", before)


@pytest.mark.asyncio
async def test_a_lower_user_with_the_lock_cannot_write_a_child_of_a_complex_variable(empty_server) -> None:
    machine = await empty_server.add_machine(LevelMachine())
    part = machine.parameter_set.Part
    before = await part.read()

    async with Client(url(empty_server, "planner")) as client:
        await take_the_lock(client, machine, "planner")
        status = await status_of(client.get_node(part["Length"].ua_node.nodeid).write_value(SEVEN))

    assert (status, await part.read()) == ("BadUserAccessDenied", before)


@pytest.mark.asyncio
async def test_a_lower_user_with_the_lock_cannot_write_a_frame(empty_server) -> None:
    machine = await empty_server.add_machine(FrameMachine())
    frame = machine.spatial_object.position_frame
    before = await frame.ua_node.read_value()

    async with Client(url(empty_server, "planner")) as client:
        await take_the_lock(client, machine, "planner")
        node = client.get_node(frame.ua_node.nodeid)
        status = await status_of(node.write_value(ua.Variant(MOVED, ua.VariantType.ExtensionObject)))

    assert (status, await frame.ua_node.read_value()) == ("BadUserAccessDenied", before)


@pytest.mark.asyncio
async def test_a_user_at_the_level_with_the_lock_writes_the_variable(empty_server) -> None:
    machine = await empty_server.add_machine(LevelMachine())
    variable = machine.parameter_set.Setpoint

    async with Client(url(empty_server, "operator")) as client:
        await take_the_lock(client, machine, "operator")
        status = await status_of(client.get_node(variable.ua_node.nodeid).write_value(SEVEN))

    assert (status, await variable.read()) == ("Good", 7.0)


@pytest.mark.asyncio
async def test_a_user_at_the_level_with_the_lock_writes_the_frame(empty_server) -> None:
    machine = await empty_server.add_machine(FrameMachine())
    frame = machine.spatial_object.position_frame

    async with Client(url(empty_server, "operator")) as client:
        await take_the_lock(client, machine, "operator")
        node = client.get_node(frame.ua_node.nodeid)
        status = await status_of(node.write_value(ua.Variant(MOVED, ua.VariantType.ExtensionObject)))

    assert (status, await frame.ua_node.read_value()) == ("Good", MOVED)


@pytest.mark.asyncio
async def test_the_lock_of_another_user_keeps_a_user_at_the_level_from_writing(empty_server) -> None:
    """``watchdog`` has access level 20 like ``operator``; only the lock of ``operator`` keeps it from writing."""
    machine = await empty_server.add_machine(LevelMachine())
    variable = machine.parameter_set.Setpoint
    before = await variable.read()

    async with Client(url(empty_server, "operator")) as operator:
        await take_the_lock(operator, machine, "operator")
        async with Client(url(empty_server, "watchdog")) as watchdog:
            status = await status_of(watchdog.get_node(variable.ua_node.nodeid).write_value(SEVEN))

    assert (status, await variable.read()) == ("BadUserAccessDenied", before)


@pytest.mark.asyncio
async def test_a_lower_user_cannot_write_a_variable_with_bypass_lock(empty_server) -> None:
    machine = await empty_server.add_machine(BypassMachine())
    variable = machine.parameter_set.Setpoint
    before = await variable.read()

    async with Client(url(empty_server, "planner")) as client:
        status = await status_of(client.get_node(variable.ua_node.nodeid).write_value(SEVEN))

    assert (status, await variable.read()) == ("BadUserAccessDenied", before)


@pytest.mark.asyncio
async def test_a_lower_user_cannot_write_a_child_of_a_complex_variable_with_bypass_lock(empty_server) -> None:
    machine = await empty_server.add_machine(BypassMachine())
    part = machine.parameter_set.Part
    before = await part.read()

    async with Client(url(empty_server, "planner")) as client:
        status = await status_of(client.get_node(part["Length"].ua_node.nodeid).write_value(SEVEN))

    assert (status, await part.read()) == ("BadUserAccessDenied", before)


@pytest.mark.asyncio
async def test_a_user_at_the_level_writes_a_variable_with_bypass_lock_without_the_lock(empty_server) -> None:
    machine = await empty_server.add_machine(BypassMachine())
    variable = machine.parameter_set.Setpoint

    async with Client(url(empty_server, "operator")) as client:
        status = await status_of(client.get_node(variable.ua_node.nodeid).write_value(SEVEN))

    assert (status, await variable.read()) == ("Good", 7.0)
