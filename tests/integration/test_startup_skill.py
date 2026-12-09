# SPDX-FileCopyrightText: 2026 OpenSMI Contributors
#
# SPDX-License-Identifier: MIT

import asyncio

import pytest
from asyncua import ua
from opensmi.core import SkillState
from typing_extensions import override

from opensmi.server import BaseComponent, BaseMachine, BaseMachineryItem, BaseSkillContinuous, SkillSet
from opensmi.server.base_startup_skill import BaseStartupSkill
from opensmi.server.mixins import NotificationForwarderMixin, ParentMixin, SkillSetMixin


class _StartupSkill(BaseStartupSkill):
    @override
    async def _handle_running(self) -> None:
        pass


class _ContinuousSkill(BaseSkillContinuous):
    @override
    async def _handle_running(self) -> None:
        pass


class _SkillSet(SkillSet):
    ContinuousSkill: _ContinuousSkill
    StartupSkill: _StartupSkill


class _TestMachine(
    SkillSetMixin[_SkillSet],
    BaseMachine,
):
    __test__ = False

    async def _init(self) -> None:
        await super()._init()

        await self.add_skill(_ContinuousSkill(name="ContinuousSkill"))
        await self.add_skill(_StartupSkill())

    async def _write_identification(self) -> None:
        # These identification variables must be set for machines
        await self.identification.SerialNumber.write("1234-56789-abc")
        await self.identification.ProductInstanceUri.write("urn:smartfactory.de-model:snr-1234-56789-abc")
        await self.identification.Manufacturer.write(
            ua.LocalizedText("Technologie-Initiative SmartFactory KL e. V.", "de-DE")
        )


class _TestComponent(
    SkillSetMixin[_SkillSet],
    ParentMixin[BaseMachineryItem],
    NotificationForwarderMixin,
    BaseComponent,
):
    __test__ = False

    async def _init(self) -> None:
        await super()._init()

        await self.add_skill(_ContinuousSkill(name="ContinuousSkill"))
        await self.add_skill(_StartupSkill())

    async def _write_identification(self) -> None:
        await self.identification.SerialNumber.write("component-1")
        await self.identification.Manufacturer.write(
            ua.LocalizedText("Technologie-Initiative SmartFactory KL e. V.", "de-DE")
        )


@pytest.mark.asyncio
async def test_halting_startup_skill_does_not_wait_for_itself(server) -> None:
    machine = _TestMachine()

    async with server:
        await server.add_machine(machine)
        startup_skill = machine.skill_set.StartupSkill
        continuous_skill = machine.skill_set.ContinuousSkill
        await server.start(blocking=False)

        await startup_skill.reset()
        await startup_skill.wait_for_state(SkillState.READY)
        await startup_skill.start()  # its starting handler resets the other skills
        await startup_skill.wait_for_state(SkillState.RUNNING)
        await continuous_skill.start()
        await continuous_skill.wait_for_state(SkillState.RUNNING)

        await startup_skill.halt()
        async with asyncio.timeout(5):  # a handler that also halts its own skill waits the 60 s halt timeout
            await startup_skill.wait_for_state(SkillState.HALTED)
        assert continuous_skill.current_state == SkillState.HALTED


@pytest.mark.asyncio
async def test_halting_startup_skill_halts_component_with_startup_skill(server) -> None:
    machine = _TestMachine()

    async with server:
        await server.add_machine(machine)
        component = await machine.add_component(_TestComponent(name="Component"))
        startup_skill = machine.skill_set.StartupSkill
        component_startup_skill = component.skill_set.StartupSkill
        component_continuous_skill = component.skill_set.ContinuousSkill
        await server.start(blocking=False)

        await startup_skill.reset()
        await startup_skill.wait_for_state(SkillState.READY)
        await startup_skill.start()  # its starting handler resets the component, which starts its StartupSkill
        await startup_skill.wait_for_state(SkillState.RUNNING)
        await component_startup_skill.wait_for_state(SkillState.RUNNING)
        await component_continuous_skill.start()
        await component_continuous_skill.wait_for_state(SkillState.RUNNING)

        await startup_skill.halt()
        async with asyncio.timeout(5):  # each StartupSkill that also halts itself adds the 60 s halt timeout
            await startup_skill.wait_for_state(SkillState.HALTED)
        assert component_startup_skill.current_state == SkillState.HALTED
        assert component_continuous_skill.current_state == SkillState.HALTED


class _ComponentStartupSkill(ParentMixin["_TypedComponent"], BaseStartupSkill):
    """A StartupSkill that states its parent, as any other skill does."""

    @override
    async def _handle_starting(self) -> None:
        await super()._handle_starting()
        self.parent.startups += 1  # an attribute only `_TypedComponent` has

    @override
    async def _handle_running(self) -> None:
        pass


class _TypedSkillSet(SkillSet):
    StartupSkill: _ComponentStartupSkill
    ContinuousSkill: _ContinuousSkill


class _TypedComponent(
    SkillSetMixin[_TypedSkillSet],
    ParentMixin[BaseMachineryItem],
    NotificationForwarderMixin,
    BaseComponent,
):
    __test__ = False

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.startups = 0

    async def _init(self) -> None:
        await super()._init()

        await self.add_skill(_ContinuousSkill(name="ContinuousSkill"))
        await self.add_skill(_ComponentStartupSkill())

    async def _write_identification(self) -> None:
        await self.identification.SerialNumber.write("component-2")
        await self.identification.Manufacturer.write(
            ua.LocalizedText("Technologie-Initiative SmartFactory KL e. V.", "de-DE")
        )


@pytest.mark.asyncio
async def test_startup_skill_with_typed_parent_starts_and_halts_it(server) -> None:
    machine = _TestMachine()

    async with server:
        await server.add_machine(machine)
        component = await machine.add_component(_TypedComponent(name="Component"))
        startup_skill = component.skill_set.StartupSkill
        continuous_skill = component.skill_set.ContinuousSkill
        await server.start(blocking=False)

        assert startup_skill.parent is component

        await startup_skill.reset()
        await startup_skill.wait_for_state(SkillState.READY)
        await startup_skill.start()
        async with asyncio.timeout(5):
            await startup_skill.wait_for_state(SkillState.RUNNING)
            await continuous_skill.wait_for_state(SkillState.READY)  # reset by the starting handler
        assert component.startups == 1

        await startup_skill.halt()
        async with asyncio.timeout(5):
            await startup_skill.wait_for_state(SkillState.HALTED)
            await continuous_skill.wait_for_state(SkillState.HALTED)


@pytest.mark.asyncio
async def test_startup_skill_with_typed_parent_rejects_another_parent(server) -> None:
    machine = _TestMachine()

    async with server:
        await server.add_machine(machine)
        startup_skill = _ComponentStartupSkill(handle_status_change=False)

        with pytest.raises(TypeError, match="Expected _TypedComponent"):
            startup_skill.parent = machine
