# SPDX-FileCopyrightText: 2026 OpenSMI Contributors
#
# SPDX-License-Identifier: MIT

"""A Halt during a waiting custom start condition (``_condition_start_allowed()``) must not be overridden.

Regression tests for issue #10: ``transitions`` determines the source state when a trigger begins and sets the
destination after the conditions, so a Start whose custom start condition waited set a skill from Halted to Starting
if a Halt came meanwhile. The second test runs twice, once for each origin of the Halt.

They run without a server. The test skills follow ``BaseTestSkill`` in ``tests/unit/test_skill_logic_mixins.py``:
mocks for the OPC UA nodes, the built-in conditions return ``True``. The custom start condition is written as a
skill author would write it: it waits 0.5 s, like a condition that waits for the answer of a device. The Halt comes
as soon as the condition has started; the test then waits until ``start()`` has returned and the skill has settled.
The condition ends by itself, so the tests also work if a fix makes the Halt wait until the start has finished.

The first two tests expect: after the Halt, the halted skill does not reach Running and, as they do not reset it, does
not leave Halted; shortly after the condition has ended, it is Halted. The third resets the child after the Halt, while
the condition still waits, and expects that the start from before the Halt does not start it again. A fix that only
compares the state would let that start through, because after the Reset the child is Ready again. The fourth checks
that a Start over OPC UA that did not happen does not answer Good. All tests leave open whether the Halt cancels the
waiting start or takes effect right after the start, before the skill reaches Running, and whether a cancelled start
returns or raises.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from pathlib import PurePosixPath
from unittest.mock import AsyncMock, MagicMock

import pytest
from asyncua import ua
from opensmi.core import SkillState
from typing_extensions import override

from opensmi.server import BaseSkill
from opensmi.server.interfaces import AbstractUaObject
from opensmi.server.mixins.skill_logic_mixins import ContinuousSkillLogicMixin, FiniteSkillLogicMixin
from opensmi.server.protocols import UserAuthorization
from opensmi.server.ua_object import UaObjectDefinition
from opensmi.server.user import INTERNAL_USER

CONDITION_SECONDS = 0.5  # how long the waiting custom start condition takes


class StartConditionTestSkill(BaseSkill):
    """Skill with mocked OPC UA nodes and a custom start condition that can wait."""

    def __init__(self, name: str) -> None:
        self.condition_waits = False  # if True, the custom start condition waits CONDITION_SECONDS
        self.condition_started = asyncio.Event()
        self.running: Callable[[], Awaitable[None]] | None = None  # body of the Running handler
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
        pass

    @override
    async def _condition_access_allowed(self, user: UserAuthorization) -> bool:
        return True

    @override
    async def _condition_startup_completed(self, user: UserAuthorization) -> bool:
        return True

    @override
    async def _condition_dependencies_ready(self, _user: UserAuthorization) -> bool:
        return True

    @override
    async def _condition_start_allowed(self, _user: UserAuthorization) -> bool:
        if self.condition_waits:  # the custom start condition, e.g. waiting for the answer of a device
            self.condition_started.set()
            await asyncio.sleep(CONDITION_SECONDS)
        return True

    async def _handle_resetting(self) -> None:
        pass

    async def _handle_starting(self) -> None:
        pass

    async def _handle_running(self) -> None:
        if self.running is not None:
            await self.running()

    async def _handle_halting(self) -> None:
        pass

    async def _handle_suspending(self) -> None:
        pass

    async def _handle_completing(self) -> None:
        pass


class FiniteStartConditionTestSkill(StartConditionTestSkill, FiniteSkillLogicMixin):
    @override
    async def _get_definition(self) -> UaObjectDefinition:  # MRO
        return await FiniteSkillLogicMixin._get_definition(self)


class ContinuousStartConditionTestSkill(StartConditionTestSkill, ContinuousSkillLogicMixin):
    @override
    async def _get_definition(self) -> UaObjectDefinition:  # MRO
        return await ContinuousSkillLogicMixin._get_definition(self)


def written_states(skill: StartConditionTestSkill) -> list[SkillState]:
    """States written to the (mocked) OPC UA ``CurrentState`` node, in order."""
    return [call.args[0] for call in skill._ua_state_nodes.write.await_args_list]


async def ready(*skills: StartConditionTestSkill) -> None:
    for skill in skills:
        await skill.reset()
        await skill.wait_for_state(SkillState.READY)


async def settle(skill: StartConditionTestSkill, state: SkillState, timeout: float = 1.0) -> None:
    """Wait until the skill is in this state, at most ``timeout`` seconds.

    Unlike ``wait_until()`` in ``test_skill_logic_mixins.py``, a timeout does not fail the test; the asserts that
    follow decide and name the states the skill went through.
    """
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(timeout):
            while skill.current_state != state:
                await asyncio.sleep(0.001)


async def let_other_tasks_end() -> None:
    """Wait at most 1 s for tasks the skills still run, e.g. a halting task, so that no test leaves tasks behind."""
    others = asyncio.all_tasks() - {asyncio.current_task()}
    if others:  # asyncio.wait() rejects an empty set
        await asyncio.wait(others, timeout=1)


def assert_halted_for_good(skill: StartConditionTestSkill, written_before_halt: int) -> None:
    """Expectation of the first two tests: they do not reset the skill, so once it is Halted, it must stay Halted."""
    after = written_states(skill)[written_before_halt:]
    names = [state.name for state in after]
    if SkillState.HALTED in after:
        left_to = [state for state in after[after.index(SkillState.HALTED) + 1 :] if state != SkillState.HALTED]
        assert not left_to, f"{skill.name} left Halted without Reset: {names}"
    assert SkillState.RUNNING not in after, f"{skill.name} reached Running after the Halt: {names}"
    assert skill.current_state == SkillState.HALTED, f"{skill.name} ended in {skill.current_state.name}: {names}"


@pytest.mark.asyncio
async def test_halt_on_child_during_custom_start_condition() -> None:
    """A composite skill starts a child with a waiting custom start condition; halt() on the child meanwhile."""
    child = FiniteStartConditionTestSkill("Child")
    child.condition_waits = True
    composite = FiniteStartConditionTestSkill("Composite")
    start_returned = asyncio.Event()

    async def call_child() -> None:  # Running handler of the composite skill
        try:
            async with composite.call_other_finite_skill(child, timeout=5):
                start_returned.set()  # start() of the child has returned
        finally:
            start_returned.set()  # also if it raised

    composite.running = call_child
    await ready(child, composite)
    await composite.start()
    await asyncio.wait_for(child.condition_started.wait(), 1)
    written_before_halt = len(written_states(child))

    await child.halt()
    await asyncio.wait_for(start_returned.wait(), 5)
    await settle(child, SkillState.HALTED)
    await let_other_tasks_end()

    assert_halted_for_good(child, written_before_halt)


@pytest.mark.asyncio
@pytest.mark.parametrize("in_own_task", [False, True], ids=["from_handler", "from_task_of_handler"])
async def test_halt_from_handler_during_custom_start_condition_of_direct_start(in_own_task: bool) -> None:
    """One task starts a monitoring skill A, then a skill B with a waiting custom start condition.

    Meanwhile, a handler of A calls halt() on B, itself or in a task it creates. The task stands for the connection
    of a client, so both starts are direct starts.
    """
    a = ContinuousStartConditionTestSkill("A")
    b = FiniteStartConditionTestSkill("B")
    b.condition_waits = True
    written_before_halt: list[int] = []

    async def monitor() -> None:  # Running handler of A, e.g. a monitoring that detects a fault
        await b.condition_started.wait()
        written_before_halt.append(len(written_states(b)))
        if in_own_task:  # a task the handler creates, e.g. for each fault it detects
            await asyncio.create_task(b.halt())
        else:
            await b.halt()
        await asyncio.Event().wait()  # A keeps running

    a.running = monitor
    await ready(a, b)

    async def connection() -> None:  # both starts from this one task; returns when start() of B has returned
        await a.start()
        await a.wait_for_state(SkillState.RUNNING)
        with contextlib.suppress(Exception):  # a fix may let start() of B raise once the Halt has stopped it
            await b.start()

    await asyncio.wait_for(asyncio.create_task(connection()), 5)
    await settle(b, SkillState.HALTED)
    await a.halt()  # end the monitoring before the asserts
    await a.wait_for_state(SkillState.HALTED)
    await let_other_tasks_end()  # the halting task of A and its cancelled running task

    assert_halted_for_good(b, written_before_halt[0])


@pytest.mark.asyncio
async def test_reset_after_halt_on_child_during_custom_start_condition() -> None:
    """As the first test, but a client resets the child after the Halt while its custom start condition still waits.

    The start from before the Halt must not start the child after the Reset: it stays in Ready until someone starts it
    again. A fix that only compares the state would let that start through, because after the Reset the child is Ready
    again; a fix has to notice that the skill changed its state in between.
    """
    child = FiniteStartConditionTestSkill("Child")
    child.condition_waits = True
    composite = FiniteStartConditionTestSkill("Composite")
    start_returned = asyncio.Event()

    async def call_child() -> None:  # Running handler of the composite skill
        try:
            async with composite.call_other_finite_skill(child, timeout=0.5):
                start_returned.set()  # start() of the child has returned
        finally:
            start_returned.set()  # also if it raised

    composite.running = call_child
    await ready(child, composite)
    await composite.start()
    await asyncio.wait_for(child.condition_started.wait(), 1)

    halt = asyncio.create_task(child.halt())  # a fix may let the Halt wait until the start has finished
    await settle(child, SkillState.HALTED)
    await asyncio.wait_for(halt, 5)
    written_before_reset = len(written_states(child))
    await child.reset()
    await settle(child, SkillState.READY)
    await asyncio.wait_for(start_returned.wait(), 5)
    await let_other_tasks_end()

    after = written_states(child)[written_before_reset:]
    names = [state.name for state in after]
    started = [state for state in after if state in (SkillState.STARTING, SkillState.RUNNING)]
    assert not started, f"{child.name} started after the Reset without a new Start: {names}"
    assert child.current_state == SkillState.READY, f"{child.name} ended in {child.current_state.name}: {names}"


@pytest.mark.asyncio
async def test_start_over_opc_ua_that_did_not_happen_answers_bad_invalid_state() -> None:
    """As the second test, from the handler, but the start of B comes over OPC UA, i.e. through ``try_trigger()``.

    The Halt keeps B from starting, so the answer to the Start must not be Good.
    """
    a = ContinuousStartConditionTestSkill("A")
    b = FiniteStartConditionTestSkill("B")
    b.condition_waits = True

    async def monitor() -> None:  # Running handler of A
        await b.condition_started.wait()
        await b.halt()
        await asyncio.Event().wait()  # A keeps running

    a.running = monitor
    await ready(a, b)
    answers: list[ua.StatusCode] = []

    async def connection() -> None:  # both starts from this one task, as over one connection
        await a.start()
        await a.wait_for_state(SkillState.RUNNING)
        answers.append(await b._machine.try_trigger(INTERNAL_USER, "start"))

    await asyncio.wait_for(asyncio.create_task(connection()), 5)
    await settle(b, SkillState.HALTED)
    await a.halt()  # end the monitoring before the asserts
    await a.wait_for_state(SkillState.HALTED)
    await let_other_tasks_end()

    assert [answer.name for answer in answers] == ["BadInvalidState"]
    assert b.current_state == SkillState.HALTED
