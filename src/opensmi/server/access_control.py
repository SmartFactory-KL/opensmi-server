# SPDX-FileCopyrightText: 2026 OpenSMI Contributors
#
# SPDX-License-Identifier: MIT

"""Client authentication & authorization."""

from __future__ import annotations

import asyncio
import inspect
from asyncio import Task
from dataclasses import dataclass
from inspect import currentframe
from types import MappingProxyType
from typing import TYPE_CHECKING

import structlog
from asyncua import ua
from asyncua.common.utils import ServiceError
from asyncua.crypto.permission_rules import UserRole
from asyncua.server.address_space import AddressSpace, AttributeService, MethodService
from asyncua.server.internal_session import InternalSession, SessionState
from asyncua.server.user_managers import UserManager
from asyncua.ua import UaStatusCodeError
from asyncua.ua.status_codes import StatusCodes
from opensmi.core import AsyncTaskMixin
from opensmi.core.errors import OutOfRangeError
from opensmi.core.signal import Signal
from typing_extensions import override

from opensmi.server.config import AccessControlConfiguration
from opensmi.server.protocols import SessionProtocol, UserAuthorization
from opensmi.server.ua_variable import UaVariable
from opensmi.server.user import User

if TYPE_CHECKING:
    from asyncua.server.internal_server import InternalServer

    from ._server import Server
    from .lock import Lock as Lock


class AccessControl(UserManager, AsyncTaskMixin):
    """Handles user authentication."""

    def __init__(self, *, config: AccessControlConfiguration) -> None:
        """Construct new instance using provided ``config``."""
        self.config = config
        self.logger: structlog.stdlib.BoundLogger = structlog.getLogger("opensmi.AccessControl")
        self._sessions: set[SessionProtocol] = set()
        self.minimum_access: int = int(self.config.minimum_access_level)
        self._lock: asyncio.Lock = asyncio.Lock()

        self._users: dict[str, User] = {config.name: User(config=config) for config in self.config.users}

        self.on_session_accepted = Signal[SessionProtocol]()
        self.on_session_closed = Signal[SessionProtocol]()

        self.running: bool = True
        self._task_check_closed_session: Task[None] = asyncio.create_task(
            self._check_for_closed_sessions_loop(), name="AccessControl_check_for_closed_sessions"
        )

    @property
    def users(self) -> MappingProxyType[str, User]:
        """Read-only mapping of users."""
        return MappingProxyType(self._users)

    @property
    def sessions(self) -> tuple[SessionProtocol, ...]:
        """Read-only sequence of sessions."""
        return tuple(self._sessions)

    async def _add_session(self, session: SessionProtocol) -> None:
        self.logger.debug("Adding session", username=session.user, client=session.name)
        async with self._lock:
            if isinstance(session.user, User):
                user: User = session.user
                await user.add_session(session)
            else:
                self.logger.error("Unknown session user!", user=session.user)
            self._sessions.add(session)
        await self.on_session_accepted.send(session)

    async def _remove_session(self, session: SessionProtocol) -> None:
        self.logger.debug("Removing session", username=session.user, client=session.name)
        async with self._lock:
            if isinstance(session.user, User):
                user: User = session.user
                await user.remove_session(session)
            self._sessions.discard(session)

        await self.on_session_closed.send(session)

    async def _check_for_closed_sessions_loop(self, *, interval: float = 1) -> None:
        """Continuously check for closed sessions while running.

        :param interval: Time to sleep between check in seconds.
        """
        while self.running:
            try:
                remove_list = [session for session in self._sessions if session.state == SessionState.Closed]

                for session in remove_list:
                    await self._remove_session(session)
            except Exception as err:
                self.logger.warning("Error while checking for closed sessions!", err=err)

            await asyncio.sleep(interval)

    @override
    def get_user(  # pyright: ignore[reportIncompatibleMethodOverride]
        self,
        iserver: InternalServer,
        username: str | None = None,
        password: str | bytes | None = None,
        certificate: bytes | None = None,
    ) -> User | None:
        """Check whether given user credentials are correct and allowed to log in.

        :return: User instance if user is allowed to log in, None otherwise.
        :raises ServiceError: Contains OPC UA status code: If username or password are missing →
            ``BadIdentityTokenInvalid`` and if credentials correct, but multiple logins are not allowed →
            ``BadIdentityTokenRejected``.
        """
        if username is None or password is None:
            self.logger.warning("Received invalid username and/or password!")
            raise ServiceError(ua.status_codes.StatusCodes.BadIdentityTokenInvalid)

        # grab the session via inspection, this method is called by the corresponding internal session
        session = currentframe().f_back.f_locals["self"]  # pyright: ignore[reportOptionalMemberAccess, reportAny]
        if not isinstance(session, InternalSession):
            msg = (
                "Could not grab internal session, it's a very likely asyncua update broke the dirty hack. Please "
                "notify the maintainer of the OpenSMI library!"
            )
            raise TypeError(msg)

        logger = self.logger.bind(user=username, session_name=session.name)

        try:
            user = self._users[username]
        except KeyError:
            logger.warning("Access denied, unknown username!")
            return None

        logger = logger.bind(user=str(user))

        if not user.check_password(password):
            logger.warning("Access denied, wrong password!")
            return None

        # new connection
        if user.allow_multiple or not user.present:
            self._create_task(
                self._add_session(session),  # pyright: ignore[reportArgumentType]
                name="AccessControl_add_session",
            )
            logger.info("Access granted!")
            return user

        # always allow reconnections if sessions match exactly
        for user_session in user.sessions:
            if user_session == session:
                logger.info("Access granted, reusing existing session!")
                return user

        # check for a reconnection attempt of already logged-in user (thx to FeDi)
        if self.config.allow_reconnection_from_same_host:  # new session
            for user_session in user.sessions:
                # ensure if IP-addresses are equal AND the username is equal to the one of that specific IP-Address
                if (user_session.name[0] == session.name[0]) and (user_session.user.name == username):
                    self._create_task(user_session.close_session(delete_subs=False), name="AccessControl_close_session")
                    self._create_task(
                        self._add_session(session),  # pyright: ignore[reportArgumentType]
                        name="AccessControl_add_session",
                    )
                    logger.info("Access granted (again)!")
                    return user

        logger.warning("Access denied, already logged in!")
        raise ServiceError(ua.status_codes.StatusCodes.BadIdentityTokenRejected)


class AccessControlAttributeService(AttributeService):
    """AccessControl based AttributeService for OPC-UA.

    Requires a user to obtain exclusive access right the machine/component.
    Note that most variables are read-only, see OPC-UA write masks.
    """

    def __init__(self, *, aspace: AddressSpace, server: Server):
        """Construct a new instance."""
        super().__init__(aspace)
        self._server: Server = server
        self._access_control: AccessControl = self._server.access_control

    @override
    async def write(  # pyright: ignore[reportIncompatibleMethodOverride]
        self,
        params: ua.WriteParameters,
        user: UserAuthorization | None = None,
    ) -> list[ua.StatusCode]:
        result: list[ua.StatusCode] = []
        is_admin = user is not None and user.role == UserRole.Admin

        for ua_write_value in params.NodesToWrite:
            # we care only about value writes
            if ua_write_value.AttributeId == ua.AttributeIds.Value:  # pyright: ignore[reportPrivateImportUsage]
                ua_object = self._server.get_ua_object_optional(ua_write_value.NodeId)

                if ua_object is None:
                    # only allow internal writes to non UaObject mapped nodes
                    if not is_admin:
                        result.append(ua.StatusCode(ua.UInt32(StatusCodes.BadUserAccessDenied)))
                        continue
                elif not user or not ua_object.access_allowed(user):
                    result.append(ua.StatusCode(ua.UInt32(StatusCodes.BadUserAccessDenied)))
                    continue

                if isinstance(ua_object, UaVariable):
                    # one write at a time per complex variable: a leaf write merges into the parent's current value
                    async with ua_object.tree_lock:
                        try:
                            # the Variant, not only its value: a child of a complex variable checks its VariantType
                            variant = ua_write_value.Value.Value
                            # a bad status has no value (asyncua stores null), so there is no value to check
                            status = ua_write_value.Value.StatusCode
                            if status is None or not status.is_bad():
                                await ua_object.write_check(variant)
                            # a complex variable: the children (or the parent) get their part in the same call
                            write_values = await ua_object.sync_writes(ua_write_value)
                        except UaStatusCodeError as err:
                            result.append(ua.StatusCode(err.code))
                            continue
                        except OutOfRangeError as err:
                            await ua_object.ua_log_error(err.msg, code=err.error_code)
                            result.append(ua.StatusCode(ua.UInt32(StatusCodes.BadOutOfRange)))
                            continue

                        result_sync = await super().write(ua.WriteParameters(write_values), user)  # pyright: ignore[reportArgumentType]
                        result.append(next((code for code in result_sync if not code.is_good()), result_sync[0]))
                        continue

            # no failed checks? use default asyncua behavior:
            result_super: list[ua.StatusCode] = await super().write(ua.WriteParameters([ua_write_value]), user)  # pyright: ignore[reportArgumentType]
            result.extend(result_super)

        return result


@dataclass
class SessionUaVariant:
    """Dummy ``UaVariant`` containing the session for OPC UA method call callbacks."""

    Value: InternalSession


class AccessControlMethodService(MethodService):
    """OPC UA Method Server set implementation that provides session to method call callbacks."""

    @override
    async def _run_method(self, func, parent, *args) -> None:  # noqa: ANN001
        # grab the session via inspection
        session = currentframe().f_back.f_back.f_back.f_locals["self"]  # pyright: ignore[reportOptionalMemberAccess]
        if not isinstance(session, InternalSession):
            msg = (
                "Could not grab internal session, it's a very likely asyncua update broke the dirty hack. "
                "Please notify the maintainer of the OpenSMI library!"
            )
            raise TypeError(msg)

        assert inspect.iscoroutinefunction(func)  # we only use coroutines
        return await func(parent, SessionUaVariant(session), *args)  # pyright: ignore[reportAny]
