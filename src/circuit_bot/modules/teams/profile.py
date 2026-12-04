import io
from pathlib import Path
from typing import TYPE_CHECKING

import discord

from ...core.database import RecordNotFoundError
from ...core.profile import Profile
from .errors import TeamWithoutRole
from .models import ApplicationRow, TeamRow

if TYPE_CHECKING:
    from .service import TeamService

__all__ = ("ApplicationProfile", "TeamProfile")


class ApplicationProfile(Profile["TeamService"]):
    """One application, filled in on demand.

    Seeded with the row its caller just read, so asking for it again costs
    nothing.  The team, logo, and lineage parts follow the application.
    """

    def __init__(self, service: "TeamService", application_id: int) -> None:
        super().__init__(service=service)

        self.application_id = application_id

    async def application(self) -> ApplicationRow | None:
        """The application's row, or ``None`` if there's no such application."""
        return await self.ensure_part(ApplicationRow, self.service.find_application_by_id, self.application_id)

    async def team(self) -> TeamRow | None:
        """The team approved from this application, or ``None``."""
        application = await self.application()

        if application is None:
            return None

        return await self.ensure_part(TeamRow, self.service.team_from_application, application.id)

    async def team_profile(self) -> TeamProfile | None:
        """The approved team's profile, seeded with its row, or ``None``."""
        team = await self.team()

        if team is None:
            return None

        profile = self.service.profile(team.id)
        profile.set_part(TeamRow, team)

        return profile

    async def logo_file(self, *, stem: str = "logo") -> discord.File | None:
        """The application's stored logo as a File ready to attach, or ``None``."""
        application = await self.application()

        if application is None:
            return None

        async def bytes_to_file(b: bytes | None) -> discord.File | None:
            if not b:
                return None

            suffix = Path(application.logo_filename).suffix if application.logo_filename else ""
            return discord.File(io.BytesIO(b), filename=f"{stem}-{application.id}{suffix}")

        return await self.ensure_part(discord.File, bytes_to_file, application.logo)

    async def lineage(self) -> list[TeamRow]:
        """The predecessor chain behind this application, oldest first, or ``[]``."""
        application = await self.application()

        if application is None:
            return []

        return await self.service.lineage(application.previous_team_id)


class TeamProfile(Profile["TeamService"]):
    """One team, filled in on demand.

    Each part is fetched once and kept.  ``role`` and ``emoji`` self-heal: a
    Discord object deleted by hand or owned by Discord is unlinked from the
    row instead of repaired.
    """

    def __init__(self, service: "TeamService", team_id: int) -> None:
        super().__init__(service=service)

        self.team_id = team_id

    async def team(self) -> TeamRow | None:
        """The team's row, or ``None`` if there's no such team."""
        return await self.ensure_part(TeamRow, self.service.get_team, self.team_id)

    async def retrieve_team(self) -> TeamRow:
        """The team's row, or raise ``RecordNotFoundError``."""
        team = await self.team()

        if team is None:
            raise RecordNotFoundError("teams", "id", self.team_id)

        return team

    async def role(self) -> discord.Role:
        """The team's Discord role.  A team without one raises ``TeamWithoutRole``."""
        team = await self.retrieve_team()

        role = await self.ensure_part(discord.Role, self.service.role_for, team)

        if role is None:
            if team.role_snowflake is not None:
                # The service unlinked a role deleted on Discord - drop the stale row.
                self.invalidate_parts(TeamRow)
            raise TeamWithoutRole("That team has no Discord role.")

        return role

    async def emoji(self) -> discord.Emoji | None:
        """The team's Discord emoji, or ``None`` when there is none or it was unlinked."""
        team = await self.team()

        if team is None:
            return None

        emoji = await self.ensure_part(discord.Emoji, self.service.emoji_for, team)

        if emoji is None and team.emoji_snowflake is not None:
            self.invalidate_parts(TeamRow)

        return emoji

    async def format_name(self) -> str:
        """The team's display name, emoji first when there is one."""
        role = await self.role()
        emoji = await self.emoji()

        return f"{emoji} {role.name}" if emoji is not None else role.name

    async def format_mention(self) -> str:
        """The team's mention with its emoji."""
        role = await self.role()
        emoji = await self.emoji()

        return f"{emoji} {role.mention}" if emoji is not None else role.mention
