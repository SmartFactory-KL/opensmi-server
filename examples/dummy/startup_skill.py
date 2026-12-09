# SPDX-FileCopyrightText: 2026 OpenSMI Contributors
#
# SPDX-License-Identifier: CC0-1.0

from typing_extensions import override

from opensmi.server import BaseMachineryItem, BaseSkillFinalResultData
from opensmi.server.base_startup_skill import BaseStartupSkill
from opensmi.server.mixins import FinalResultDataMixin, ParentMixin


class StartupSkill(
    ParentMixin[BaseMachineryItem],  # or the type of your machine or component
    FinalResultDataMixin[BaseSkillFinalResultData],
    BaseStartupSkill,
):
    """Startup skill of the dummy machine, does nothing."""

    def __init__(self, **kwargs) -> None:
        super().__init__(minimum_access_level=2, **kwargs)

    @override
    async def _handle_running(self) -> None:
        pass
