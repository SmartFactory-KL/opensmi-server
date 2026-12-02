# SPDX-FileCopyrightText: 2026 OpenSMI Contributors
#
# SPDX-License-Identifier: MIT

"""State machine logic for both finite & continuous skills."""

from __future__ import annotations

import asyncio
import contextlib
from abc import abstractmethod
from asyncio import Task
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Literal

from asyncua import ua
from asyncua.common.methods import uamethod
from asyncua.ua import NodeId, StatusCode
from asyncua.ua.status_codes import StatusCodes as UaStatusCodes
from opensmi.core import SkillState
from opensmi.core.errors import OpenSmiRuntimeError
from opensmi.core.lifecycle_mixin import lifecycle
from opensmi.core.nodesets import SmartFactoryMachineSetNodeIds
from opensmi.core.skill_state_machine import SkillCommand, SkillTransition, transitions
from transitions import MachineError
from typing_extensions import override

from opensmi.server.base_callable import BaseCallable
from opensmi.server.interfaces import AbstractSkill, AbstractUaLogger
from opensmi.server.protocols import SessionProtocol, UserAuthorization
from opensmi.server.ua_fsm import UaFiniteStateMachine
from opensmi.server.ua_object import UaObjectDefinition
from opensmi.server.ua_variable import UaVariable
from opensmi.server.ua_variable_containers import FinalResultData
from opensmi.server.user import INTERNAL_USER

TRIGGER = Literal[
    "start",
    "halt",
    "reset",
    "suspend",
    "resetting_done",
    "halting_done",
    "starting_done",
    "running_done",
    "completing_done",
    "suspending_done",
]
"""Triggers of the skill state machine: one per skill command, and ``<state>_done`` for the internal transition leaving
that state, of which each state has at most one.

A ``<state>_done`` trigger fails in any other state, so a handler that finishes late can't advance the skill.
"""


def _trigger(transition: SkillTransition) -> TRIGGER:
    if transition.cause is not None:
        return transition.cause.value.lower()  # pyright: ignore[reportReturnType]
    return f"{transition.source.value[1].lower()}_done"  # pyright: ignore[reportReturnType]


class _SkillLogicMixin(AbstractSkill, AbstractUaLogger):
    """Base class for all python-native skills (with state machine logic)."""

    def __init__(self, **kwargs) -> None:  # TODO(CaHa): proper mixin without __init__
        """*Cooperative* constructor."""
        super().__init__(**kwargs)

        self.__tasks: dict[str, Task] = {}
        """Keeps track of tasks related to skill execution and their name. 
        These tasks will get canceled and emptied before handle_halting() is called."""

        self._resume_event: asyncio.Event = asyncio.Event()
        self._resume_event.set()  # not suspended by default
        self._paused_event: asyncio.Event = asyncio.Event()
        self._execution_counted = False
        """Whether the current execution was counted in ``SuccessfulExecutionsCount``."""

        self._machine: UaFiniteStateMachine[SkillState] = UaFiniteStateMachine(
            name=f"{self.name}_StateMachine",
            states=SkillState,
            initial=SkillState.HALTED,
            write_func=self._write_current_state,
            # a Start whose conditions wait, e.g. a custom start condition, must not override a Halt that came meanwhile
            drop_if_state_changed=("start",),
        )
        """Skill Finite State Machine."""
        self._add_transitions()

    @lifecycle(after=BaseCallable.lifecycle_callable)
    async def lifecycle_skill_state_machine(self) -> AsyncGenerator[None]:
        """Initialize the skill state machine."""
        # ensure initialization comes first
        await self._machine.init(self.ua_state_machine)
        # self.server.ua_get_node_id(SmartFactoryMachineSetNodeIds.SkillStateMachineType),
        yield
        # no shutdown

    def _add_transitions(self) -> None:
        """Add the transitions of the core spec, with the conditions of their cause and callbacks of their target."""
        conditions = self._command_conditions()
        callbacks = self._enter_callbacks()
        for transition in transitions(finite=self.is_finite, suspendable=self.is_suspendable):
            self._machine.add_transition(
                trigger=_trigger(transition),
                source=transition.source,
                dest=transition.target,
                conditions=conditions.get(transition.cause, []),
                after=callbacks.get(transition.target, []),
            )

    def _command_conditions(self) -> dict[SkillCommand | None, list[Callable[..., Awaitable[bool]]]]:
        """Return the conditions checked before a transition, by the command that causes it."""
        return {
            SkillCommand.RESET: [self._condition_access_allowed, self._condition_reset_allowed],
            SkillCommand.HALT: [self._condition_access_allowed],
            SkillCommand.START: [
                self._condition_access_allowed,
                self._condition_startup_completed,
                self._condition_dependencies_ready,
                self._condition_start_allowed,
            ],
            SkillCommand.SUSPEND: [
                self._condition_access_allowed,
                self._condition_suspend_allowed,
            ],
        }

    def _enter_callbacks(self) -> dict[SkillState, list[Callable[..., Awaitable[None]]]]:
        """Return the callbacks run after a transition, by the state it enters."""
        return {
            SkillState.RESETTING: [self._after_resetting],
            SkillState.HALTING: [self._after_halting],
            SkillState.STARTING: [self._after_starting],
            SkillState.RUNNING: [self._resume_paused_work, self._after_running],
            SkillState.SUSPENDING: [self._after_suspending],
        }

    async def _after_resetting(self, *args, **kwargs) -> None:
        """Is called by the finite state machine after the `SkillState.RESETTING` state is entered."""
        self._execution_counted = False  # every execution starts from Ready, which is only reached through Resetting
        await self._wrap_handle_method(handle_method=self._handle_resetting, success_trigger="resetting_done")

    async def _count_successful_execution(self) -> None:
        """Increment ``SuccessfulExecutionsCount`` of the final result data, if the skill has one."""
        counter = getattr(getattr(self, "final_result_data", None), "SuccessfulExecutionsCount", None)
        if counter is None:
            return
        old_value: int | None = await counter.read()
        new_value = old_value + 1 if old_value is not None else 1
        await counter.write(new_value)
        self._execution_counted = True
        self.logger.debug("Updated successful executions count", new_value=new_value)

    async def _after_halting(self, *args, **kwargs) -> None:
        """Is called by the finite state machine after the `SkillState.HALTING` state is entered."""
        # prevent infinite loop
        await self._wrap_handle_method(
            handle_method=self._handle_halting,
            success_trigger="halting_done",
            fail_trigger="halting_done",
            cancel_others=True,
        )

    async def _after_starting(self, *args, **kwargs) -> None:
        """Is called by the finite state machine after the `SkillState.STARTING` state is entered."""
        await self._wrap_handle_method(handle_method=self._handle_starting, success_trigger="starting_done")

    async def _resume_paused_work(self, *args, **kwargs) -> None:
        """Is called by the finite state machine after the `SkillState.RUNNING` state is entered.

        Work paused at a suspend point continues only now, not while the skill is still starting.
        """
        self._resume_event.set()

    @abstractmethod
    async def _after_running(self, *args, **kwargs) -> None:
        raise NotImplementedError

    async def _after_suspending(self, *args, **kwargs):
        """Is called by the finite state machine after the `SkillState.SUSPENDING` state is entered."""
        self._resume_event.clear()

        async def _suspend_and_wait_for_pause() -> None:
            await self._handle_suspending()
            await self._paused_event.wait()

        await self._wrap_handle_method(handle_method=_suspend_and_wait_for_pause, success_trigger="suspending_done")

    async def _wrap_handle_method(
        self,
        *,
        handle_method: Callable[[], Awaitable],
        success_trigger: TRIGGER | None,
        fail_trigger: TRIGGER = "halt",
        cancel_others: bool = False,
    ):
        self.logger.debug(
            "_wrap_handle_method called",
            handle_method_name=handle_method.__name__,
            success_trigger=success_trigger,
            fail_trigger=fail_trigger,
            cancel_others=cancel_others,
        )

        if cancel_others:
            for task in self.__tasks.values():
                if not task.cancelled() and not task.done():
                    self.logger.debug("Canceling task...", task_name=task.get_name())
                    task.cancel()
            self.__tasks.clear()
        # else:
        #     with contextlib.suppress(ValueError):
        #         await asyncio.wait(self.tasks)  # tasks might be empty and raise a ValueError
        #         self.tasks.clear()

        async def _wrapped() -> None:
            try:
                await handle_method()
                if success_trigger is not None:
                    await self._machine.trigger(success_trigger, INTERNAL_USER)  # type: ignore
            except OpenSmiRuntimeError as err:
                await self.ua_log_error(err.msg, code=err.error_code)
                await asyncio.shield(self._machine.trigger(fail_trigger, INTERNAL_USER))  # type: ignore
            except asyncio.CancelledError:
                self.logger.debug(
                    "Task was cancelled",
                    handle_method_name=handle_method.__name__,
                )
                with contextlib.suppress(MachineError):  # we might fail due to already halting
                    await asyncio.shield(self._machine.trigger(fail_trigger, INTERNAL_USER))  # type: ignore
            except Exception as ex:
                self.logger.exception(
                    "Caught unhandled unknown exception",
                    handle_method_name=handle_method.__name__,
                )
                await self.ua_log_error(f"Caught unhandled unknown exception: {ex}")
                await asyncio.shield(self._machine.trigger(fail_trigger, INTERNAL_USER))  # type: ignore

        def _remove_task(finished_task: Task):
            with contextlib.suppress(KeyError):
                del self.__tasks[finished_task.get_name()]
                self.logger.debug("Removed finished task", task_name=finished_task.get_name())

        task_name = f"Task_{self.name}_{handle_method.__name__}"
        with contextlib.suppress(KeyError):
            existing_task = self.__tasks[task_name]
            if not existing_task.done() and not existing_task.cancelled():
                self.logger.debug("Task already exists, skipping task creation!", task_name=task_name)
                return

        task = asyncio.create_task(_wrapped(), name=task_name)
        self.__tasks[task_name] = task
        task.add_done_callback(_remove_task)  # remove task when done

    ######################################
    # skill logic callbacks from the state machine

    async def _handle_resetting(self) -> None:
        """Handle user-specific logic during `SkillState.RESETTING` state.

        After this function is done, the skill will automatically advance to the `SkillState.READY` state.
        """

    async def _handle_starting(self) -> None:
        """Handle user-specific logic during the `SkillState.STARTING` state.

        After this function is done, the skill will automatically advance to the `SkillState.RUNNING` state.
        """

    @abstractmethod
    async def _handle_running(self) -> None:
        """Handle user-specific logic during the `SkillState.RUNNING` state.

        After this function is done, the skill will automatically advance to the `SkillState.COMPLETED` state
        if it is finite. Continuous skills stay in `SkillState.RUNNING`.

        **Note**: This continues to be executed during `SkillState.SUSPENDING` state. Use `_suspend_point` method to
        block the task executing this function and advance to `SkillState.SUSPENDED` state. If it returns during
        `SkillState.SUSPENDING`, a finite skill finishes suspending and completes once it is started again.
        """
        raise NotImplementedError

    async def _handle_halting(self) -> None:
        """Handle user-specific logic during the `SkillState.HALTING` state.

        After this function is done, the skill will automatically advance to the `SkillState.HALTED` state.
        """

    async def _handle_suspending(self) -> None:
        """Handle user-specific logic during the `SkillState.SUSPENDING` state.

        After this function is returns, the skill will automatically advance to the `SkillState.SUSPENDED` state.
        """

    async def _suspend_point(self) -> None:
        """Blocks if current_state is `SkillState.SUSPENDING` and allow advance to `SkillState.SUSPENDED`.

        Call from `_handle_running` at any point where it's safe to pause.
        """
        if self._resume_event.is_set():
            return

        self._paused_event.set()
        try:
            self.logger.debug("Paused at checkpoint, awaiting resume...")
            await self._resume_event.wait()
            self.logger.debug("Resumed from checkpoint")
        finally:
            self._paused_event.clear()

    ######################################
    # OPC-UA Callbacks

    @uamethod
    @override
    async def _ua_start(self, _parent: NodeId, session: SessionProtocol) -> StatusCode:
        self.logger.debug("Start method called", username=session.user.name)
        return await self._machine.try_trigger(session.user, "start")

    @uamethod
    @override
    async def _ua_suspend(self, _parent: NodeId, session: SessionProtocol) -> StatusCode:
        self.logger.debug("Suspend method called", username=session.user.name)
        return await self._machine.try_trigger(session.user, "suspend")

    @uamethod
    @override
    async def _ua_reset(self, _parent: NodeId, session: SessionProtocol) -> StatusCode:
        self.logger.debug("Reset method called", username=session.user.name)
        return await self._machine.try_trigger(session.user, "reset")

    @uamethod
    @override
    async def _ua_halt(self, _parent: NodeId, session: SessionProtocol) -> StatusCode:
        self.logger.debug("Halt method called", username=session.user.name)
        return await self._machine.try_trigger(session.user, "halt")

    ######################################
    # Internal skill interface (for composite skills)

    @override
    async def start(self) -> None:
        await self._machine.trigger("start", INTERNAL_USER)  # type: ignore

    @override
    async def suspend(self) -> None:
        if not self.is_suspendable:  # has no suspend transition to trigger
            await self.ua_log_error(f"Denied, skill '{self.path}' is not suspendable!")
            raise ua.UaStatusCodeError(UaStatusCodes.BadNotImplemented)
        await self._machine.trigger("suspend", INTERNAL_USER)  # type: ignore

    @override
    async def reset(self) -> None:
        await self._machine.trigger("reset", INTERNAL_USER)  # type: ignore

    @override
    async def halt(self) -> None:
        await self._machine.trigger("halt", INTERNAL_USER)  # type: ignore

    async def _condition_start_allowed(self, _user: UserAuthorization) -> bool:
        """Implement additional custom conditions checked before starting the skill.

        :return: Always ``True``, else an exception is raised.
        :raises UaStatusCodeError: If the skill is not allowed to start.
        """
        return True

    async def _condition_reset_allowed(self, _user: UserAuthorization) -> bool:
        """Implement additional custom conditions checked before resetting the skill.

        :return: Always ``True``, else an exception is raised.
        :raises UaStatusCodeError: If the skill is not allowed to reset.
        """
        return True

    async def _condition_suspend_allowed(self, _user: UserAuthorization) -> bool:
        """Implement additional custom conditions checked before suspending the skill.

        :return: Always ``True``, else an exception is raised.
        :raises UaStatusCodeError: If the skill is not allowed to suspend.
        """
        return True


class BaseSkillFinalResultData(FinalResultData):
    """Base final result data for skills, counting their successful executions."""

    SuccessfulExecutionsCount = UaVariable(0, resettable=False)
    """Number of successful executions of this skill since server start. A finite skill counts when it reaches
    Completed, a continuous skill once per start from Ready. Not reset by Reset."""


class ContinuousSkillLogicMixin(_SkillLogicMixin):
    """Mixin for providing continuous skill logic."""

    @override
    async def _get_definition(self) -> UaObjectDefinition:
        return UaObjectDefinition(object_type=SmartFactoryMachineSetNodeIds.ContinuousSkillType)

    @override
    async def _after_running(self, *args, **kwargs):
        """Is called by the finite state machine after `SkillState.RUNNING` is entered.

        A continuous skill never completes, so an execution counts as successful once it is running. Resuming from
        `SkillState.SUSPENDED` continues the same execution and isn't counted again.
        """
        if not self._execution_counted:
            await self._count_successful_execution()

        await self._wrap_handle_method(handle_method=self._handle_running, success_trigger=None)

    @property
    @override
    def is_finite(self) -> bool:
        return False

    @override
    async def condition_as_dependency_ready(self, _user: UserAuthorization) -> bool:
        if self.current_state not in [SkillState.READY, SkillState.RUNNING]:
            msg = (
                f"Denied, required continuous skill '{self.path}' is neither ready nor "
                f"running (state={self.current_state})!"
            )
            await self.ua_log_error(msg)
            raise ua.UaStatusCodeError(UaStatusCodes.BadStateNotActive)

        return True


class FiniteSkillLogicMixin(_SkillLogicMixin):
    """Mixin for providing finite skill logic."""

    @override
    async def _get_definition(self) -> UaObjectDefinition:
        return UaObjectDefinition(object_type=SmartFactoryMachineSetNodeIds.FiniteSkillType)

    @override
    def _enter_callbacks(self) -> dict[SkillState, list[Callable[..., Awaitable[None]]]]:
        return {**super()._enter_callbacks(), SkillState.COMPLETING: [self._after_completing]}

    @override
    async def _after_running(self, *args, **kwargs):
        """Is called by the finite state machine after the `SkillState.RUNNING` state is entered."""
        await self._wrap_handle_method(handle_method=self._run_to_completion, success_trigger="running_done")

    async def _run_to_completion(self) -> None:
        """Run `_handle_running`, then pause if a suspend was requested meanwhile.

        A skill completes only from `SkillState.RUNNING`. Work that ends while the skill is suspending is at a safe
        point to pause, so the skill finishes suspending and completes once it is started again.
        """
        await self._handle_running()
        await self._suspend_point()

    async def _after_completing(self, *args, **kwargs):
        """Is called by the finite state machine after the `SkillState.COMPLETING` state is entered."""
        await self._wrap_handle_method(handle_method=self._complete_and_count, success_trigger="completing_done")

    async def _complete_and_count(self) -> None:
        """Run `_handle_completing`, then count the execution as successful.

        Counted before the skill reaches `SkillState.COMPLETED`, so a client seeing Completed reads the new count. A
        failing `_handle_completing` halts the skill and isn't counted.
        """
        await self._handle_completing()
        await self._count_successful_execution()

    async def _handle_completing(self) -> None:
        """Handle user-specific logic during the `SkillState.COMPLETING` state.

        After this function is done, the skill will automatically advance to the `SkillState.COMPLETED` state.
        """

    @property
    @override
    def is_finite(self) -> bool:
        return True

    @override
    async def condition_as_dependency_ready(self, _user: UserAuthorization) -> bool:
        if self.current_state not in [SkillState.READY, SkillState.COMPLETED]:
            msg = (
                f"Denied, required finite skill '{self.path}' is neither ready nor completed!"
                f" (state={self.current_state})!"
            )
            await self.ua_log_error(msg)
            raise ua.UaStatusCodeError(UaStatusCodes.BadStateNotActive)

        return True
