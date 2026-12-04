# SPDX-FileCopyrightText: 2026 OpenSMI Contributors
#
# SPDX-License-Identifier: MIT

import asyncio

import pytest
from asyncua import ua
from opensmi.core import SkillState
from typing_extensions import override

from opensmi.server import BaseMachine, BaseSkillContinuous, SkillSet
from opensmi.server.base_startup_skill import BaseStartupSkill
from opensmi.server.mixins import SkillSetMixin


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
        async with asyncio.timeout(5):  # in 0.4.1, the halting handler waited 60 s for the StartupSkill itself
            await startup_skill.wait_for_state(SkillState.HALTED)
        assert continuous_skill.current_state == SkillState.HALTED
