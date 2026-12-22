# SPDX-FileCopyrightText: 2026 OpenSMI Contributors
#
# SPDX-License-Identifier: MIT

"""A halted composite skill also halts a child that is still in Starting; the child does not reach Running.

The test skills halt the skills they called in their Halting handler with ``_halt_running_called_skills()``, as
``CompositeDummySkill`` in ``examples/dummy`` does. The child's Starting handler takes ``STARTING_SECONDS``, e.g. for a
motor spinning up to speed.

1. ``halt()`` on the composite skill, which stands for a client's Halt or for server code, with the child in Running
   and with the child in Starting.
2. The composite skill halts by itself: ``call_other_finite_skill()`` gives up waiting for the child after
   ``timeout`` while the child is still in Starting. No client is involved.
3. Three levels, as in the example of ``docs/skills.md``: "PalletizeLayer" calls "PickAndPlace", which calls "MoveTo";
   ``halt()`` on "PalletizeLayer" while "MoveTo" is in Starting.
4. A continuous child, called with ``call_other_continuous_skill()``: ``halt()`` on the composite skill while the
   child is in Starting. A continuous skill has no Completed; unless it is halted, it stays in Running.
5. Two children, called one after another: ``halt()`` on the composite skill while the second child is in Starting.
   The first child has completed, and ``call_other_finite_skill()`` has reset it to Ready. The second child is halted.
   What a Halt does with the first child, which is idle, is not part of this test.

Up to v0.4.3, the five cases with a child in Starting failed: the child went on to Running, and a finite child on to
Completed. If a precondition does not hold, ``pytest.fail()`` ends the test.

The tests run without a server; as in ``tests/unit/test_skill_logic_mixins.py``, mocks stand in for the OPC UA nodes.
They leave open how the child is halted; they only expect that after the Halt, the child does not reach Running and
ends in Halted.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from pathlib import PurePosixPath
from unittest.mock import AsyncMock, MagicMock

import pytest
from opensmi.core import SkillState
from opensmi.core.errors import SkillHaltedError
from typing_extensions import override

from opensmi.server import BaseSkill
from opensmi.server.interfaces import AbstractUaObject
from opensmi.server.mixins.skill_logic_mixins import ContinuousSkillLogicMixin, FiniteSkillLogicMixin
from opensmi.server.protocols import UserAuthorization
from opensmi.server.ua_object import UaObjectDefinition

STARTING_SECONDS = 0.5  # how long the Starting handler of the child takes
RUNNING_SECONDS = 0.5  # how long the Running handler of the child takes
TIMEOUT_SECONDS = 0.2  # timeout of call_other_finite_skill() in the second test; shorter than STARTING_SECONDS
SETTLE_SECONDS = STARTING_SECONDS + RUNNING_SECONDS + 1.0  # enough for the child to end in Halted or Completed


class CompositeTestSkill(BaseSkill):
    """Skill with mocked OPC UA nodes that calls ``children`` one after another in its Running handler.

    Its Halting handler halts the skills it called, as ``CompositeDummySkill`` does. A skill without children is atomic;
    it has nothing to halt.
    """

    def __init__(
        self,
        name: str,
        *,
        children: Sequence[CompositeTestSkill] = (),
        call_timeout: float = 5.0,
        starting_seconds: float = 0.0,
        running_seconds: float = 0.0,
    ) -> None:
        self.children = children
        self.call_timeout = call_timeout
        self.starting_seconds = starting_seconds
        self.running_seconds = running_seconds
        self.errors: list[str] = []
        super().__init__(name=name, suspendable=False)
        self._ua_state_nodes = MagicMock(write=AsyncMock())
        self._logger = MagicMock()

    @property
    @override
    def is_initialized(self) -> bool:
        return True  # We cannot initialize OPC UA stuff without the server

    @property
    @override
    def path(self) -> PurePosixPath:
        return PurePosixPath(f"/Machine/{self.name}")

    @override
    async def ua_log_error(
        self, msg: str, *, severity: int = 999, code: str = "", source: AbstractUaObject | None = None
    ) -> None:
        self.errors.append(msg)

    @override
    async def _condition_access_allowed(self, user: UserAuthorization) -> bool:
        return True

    @override
    async def _condition_startup_completed(self, user: UserAuthorization) -> bool:
        return True

    @override
    async def _condition_dependencies_ready(self, _user: UserAuthorization) -> bool:
        return True

    async def _handle_resetting(self) -> None:
        pass

    async def _handle_starting(self) -> None:
        await asyncio.sleep(self.starting_seconds)  # e.g. a motor spinning up to speed

    async def _handle_running(self) -> None:
        for child in self.children:
            if child.is_finite:
                async with self.call_other_finite_skill(child, timeout=self.call_timeout):
                    pass
            else:
                await self.call_other_continuous_skill(child)
        await asyncio.sleep(self.running_seconds)

    async def _handle_halting(self) -> None:
        await self._halt_running_called_skills()  # as CompositeDummySkill in examples/dummy

    async def _handle_suspending(self) -> None:
        pass

    async def _handle_completing(self) -> None:
        pass


class FiniteCompositeTestSkill(CompositeTestSkill, FiniteSkillLogicMixin):
    @override
    async def _get_definition(self) -> UaObjectDefinition:  # MRO
        return await FiniteSkillLogicMixin._get_definition(self)


class ContinuousCompositeTestSkill(CompositeTestSkill, ContinuousSkillLogicMixin):
    @override
    async def _get_definition(self) -> UaObjectDefinition:  # MRO
        return await ContinuousSkillLogicMixin._get_definition(self)


def written_states(skill: CompositeTestSkill) -> list[SkillState]:
    """States written to the (mocked) OPC UA ``CurrentState`` node, in order."""
    return [call.args[0] for call in skill._ua_state_nodes.write.await_args_list]


async def ready(*skills: CompositeTestSkill) -> None:
    for skill in skills:
        await skill.reset()
        await skill.wait_for_state(SkillState.READY)


async def reach(skill: CompositeTestSkill, state: SkillState, seconds: float = 2.0) -> None:
    """Precondition: wait until the skill is in ``state``; otherwise fail the test."""
    try:
        async with asyncio.timeout(seconds):
            await skill.wait_for_state(state)
    except (TimeoutError, SkillHaltedError):
        pytest.fail(f"Precondition: {skill.name} did not reach {state.name}; it is in {skill.current_state.name}.")


async def settle(skill: CompositeTestSkill) -> None:
    """Wait until the skill ends in Completed or Halted, at most ``SETTLE_SECONDS``; the asserts that follow decide."""
    with contextlib.suppress(TimeoutError, SkillHaltedError):  # SkillHaltedError: it ended in Halted
        async with asyncio.timeout(SETTLE_SECONDS):
            await skill.wait_for_state(SkillState.COMPLETED)


async def let_other_tasks_end() -> None:
    """Wait at most 1 s for tasks the skills still run, so that no test leaves tasks behind."""
    others = asyncio.all_tasks() - {asyncio.current_task()}
    if others:  # asyncio.wait() rejects an empty set
        await asyncio.wait(others, timeout=1)


def assert_halted_child(child: CompositeTestSkill, written_before_halt: int) -> None:
    """Expectation: after the Halt, the child does not reach Running and ends in Halted."""
    after = written_states(child)[written_before_halt:]
    names = [state.name for state in after]
    assert SkillState.RUNNING not in after, f"{child.name} reached Running after the Halt: {names}"
    assert child.current_state == SkillState.HALTED, f"{child.name} ended in {child.current_state.name}: {names}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "child_state",
    [
        pytest.param(SkillState.RUNNING, id="child_running"),
        pytest.param(SkillState.STARTING, id="child_starting"),
    ],
)
async def test_halt_on_composite_halts_child(child_state: SkillState) -> None:
    """halt() on the composite skill while its child is in ``child_state``."""
    child = FiniteCompositeTestSkill("Child", starting_seconds=STARTING_SECONDS, running_seconds=RUNNING_SECONDS)
    composite = FiniteCompositeTestSkill("Composite", children=[child])
    await ready(child, composite)
    await composite.start()
    await reach(child, child_state)
    written_before_halt = len(written_states(child))

    await composite.halt()
    await reach(composite, SkillState.HALTED)
    await settle(child)
    await let_other_tasks_end()

    assert_halted_child(child, written_before_halt)


@pytest.mark.asyncio
async def test_composite_halting_by_itself_halts_child_in_starting() -> None:
    """The composite skill halts because call_other_finite_skill() times out while the child is in Starting."""
    child = FiniteCompositeTestSkill("Child", starting_seconds=STARTING_SECONDS, running_seconds=RUNNING_SECONDS)
    composite = FiniteCompositeTestSkill("Composite", children=[child], call_timeout=TIMEOUT_SECONDS)
    await ready(child, composite)
    await composite.start()
    await reach(child, SkillState.STARTING)
    written_before_halt = len(written_states(child))

    await reach(composite, SkillState.HALTED)
    if not composite.errors or SkillState.RUNNING in written_states(child):
        pytest.fail("Precondition: the composite skill did not halt on its timeout while the child was in Starting.")
    await settle(child)
    await let_other_tasks_end()

    assert_halted_child(child, written_before_halt)


@pytest.mark.asyncio
async def test_halt_on_top_composite_halts_grandchild_in_starting() -> None:
    """Three levels: halt() on PalletizeLayer while PickAndPlace is in Running and MoveTo in Starting."""
    move_to = FiniteCompositeTestSkill("MoveTo", starting_seconds=STARTING_SECONDS, running_seconds=RUNNING_SECONDS)
    pick_and_place = FiniteCompositeTestSkill("PickAndPlace", children=[move_to])
    palletize_layer = FiniteCompositeTestSkill("PalletizeLayer", children=[pick_and_place])
    await ready(move_to, pick_and_place, palletize_layer)
    await palletize_layer.start()
    await reach(move_to, SkillState.STARTING)
    await reach(pick_and_place, SkillState.RUNNING)
    written_before_halt = len(written_states(move_to))

    await palletize_layer.halt()
    await reach(palletize_layer, SkillState.HALTED)
    await reach(pick_and_place, SkillState.HALTED)  # the Halt reaches the middle level
    await settle(move_to)
    await let_other_tasks_end()

    assert_halted_child(move_to, written_before_halt)


@pytest.mark.asyncio
async def test_halt_on_composite_halts_continuous_child_in_starting() -> None:
    """halt() on the composite skill while a child called with call_other_continuous_skill() is in Starting."""
    child = ContinuousCompositeTestSkill("Child", starting_seconds=STARTING_SECONDS)
    composite = FiniteCompositeTestSkill("Composite", children=[child])
    await ready(child, composite)
    await composite.start()
    await reach(child, SkillState.STARTING)
    written_before_halt = len(written_states(child))

    await composite.halt()
    await reach(composite, SkillState.HALTED)
    await settle(child)  # a continuous child never completes: this returns once it is Halted, or after SETTLE_SECONDS
    try:
        assert_halted_child(child, written_before_halt)
    finally:
        if child.current_state != SkillState.HALTED:  # do not leave the child running
            await child.halt()
        await let_other_tasks_end()


@pytest.mark.asyncio
async def test_halt_on_composite_halts_second_child_in_starting() -> None:
    """halt() on the composite skill while its first child is back in Ready and its second child is in Starting."""
    first = FiniteCompositeTestSkill("First")
    second = FiniteCompositeTestSkill("Second", starting_seconds=STARTING_SECONDS, running_seconds=RUNNING_SECONDS)
    composite = FiniteCompositeTestSkill("Composite", children=[first, second])
    await ready(first, second, composite)
    await composite.start()
    await reach(second, SkillState.STARTING)
    if SkillState.COMPLETED not in written_states(first) or first.current_state != SkillState.READY:
        pytest.fail(f"Precondition: First did not complete and return to Ready; it is in {first.current_state.name}.")
    written_before_halt = len(written_states(second))

    await composite.halt()
    await reach(composite, SkillState.HALTED)
    await settle(second)
    await let_other_tasks_end()

    assert_halted_child(second, written_before_halt)
