"""The teams module's service: every read and write over applications, teams, their log, and their roster."""

import difflib
import re
from typing import TYPE_CHECKING, Any

import discord

from ...core.bluerobot.utils import context, is_managed_role, normalize
from ...core.database import DatabaseConnection
from ...core.logging import get_logger
from ...core.service import Service
from .errors import TeamError
from .models import (
    ApplicationRow,
    CreateApplication,
    CreateOwnership,
    CreateTeam,
    CreateTransactionLog,
    RosterRow,
    TeamRow,
)
from .profile import ApplicationProfile, TeamProfile

if TYPE_CHECKING:
    from ...core.bluerobot import CircuitBot

__all__ = (
    "TeamService",
    "normalize_for_similarity",
    "parse_hex_color",
    "similarity_length_bounds",
    "validate_team_color",
    "validate_team_name",
)

logger = get_logger("team_service")

# Two claimed names this alike read as the same team to a member.
SIMILARITY_THRESHOLD = 0.85

# Discord emoji names allow only letters, digits, and underscores.
EMOJI_NAME_PATTERN = re.compile(r"[^0-9A-Za-z_]+")


def validate_team_name(name: str) -> str:
    """Return *name* stripped, or refuse it - it becomes the application, role, and emoji name."""
    stripped = name.strip()

    if not 2 <= len(stripped) <= 32 or "\n" in stripped or "\t" in stripped:
        raise TeamError("Team names must be between 2 and 32 characters, with no tabs or newlines.")

    return stripped


def validate_team_color(color: int) -> None:
    """Refuse a color Discord roles can't take - it becomes the team's role color at approval."""
    if not isinstance(color, int) or isinstance(color, bool) or not 0 <= color <= 0xFFFFFF:
        raise TeamError("Team colors must be a whole number between 0 and 16777215 (#FFFFFF).")


def parse_hex_color(raw: str) -> int:
    """*raw* as an RGB int - ``5865F2`` or ``#5865F2``.  Raises ``ValueError`` on garbage."""
    parsed = int(raw.strip().lstrip("#"), 16)

    if not 0 <= parsed <= 0xFFFFFF:
        raise ValueError(f"{raw} is not a hex color.")

    return parsed


def normalize_for_similarity(name: str) -> str:
    """*name* in the shape similarity compares: lowercase, whitespace collapsed, accents folded."""
    return re.sub(r"\s+", " ", normalize(name).lower())


def similarity_length_bounds(name: str) -> tuple[int, int]:
    """The raw stored lengths that could still compare at the threshold.

    A ratio of at least 0.85 bounds the two compared lengths within a
    factor of 1.353, and normalization can shrink a stored name to about
    half its raw length, so a raw stored name up to 2.7 times the
    normalized length can still match.  The bound only narrows the scan,
    never decides similarity - the Python check still decides.
    """

    length = len(normalize_for_similarity(name))
    return int(length / 1.353), int(length * 2.706) + 1


def names_too_similar(new_name: str, claimed_name: str) -> bool:
    """Whether a member would read *claimed_name* and *new_name* as the same team.

    Names are compared through :func:`normalize_for_similarity`, so
    accents or spacing alone never make two teams read differently.
    Identical raw names return False - the unique index owns the
    exact-match reply, and its key is the raw lowercased name.
    """
    if new_name.lower() == claimed_name.lower():
        return False

    new = normalize_for_similarity(new_name)
    claimed = normalize_for_similarity(claimed_name)

    return difflib.SequenceMatcher(None, new, claimed).ratio() >= SIMILARITY_THRESHOLD


def emoji_name_for(team_name: str, application_id: int) -> str:
    """The guild emoji name for *team_name*, in Discord's letters-digits-underscore shape.

    Names are accent-folded so a team named Café gets Cafe rather than Caf_.
    A name with no ASCII left falls back to the application id, so the name
    is never empty.
    """
    name = EMOJI_NAME_PATTERN.sub("_", normalize(team_name))[:32]
    return name if len(name) >= 2 else f"team_{application_id}"


class TeamService(Service):
    """Team reads and writes over the database, the guild, and the Discord objects a team owns."""

    def __init__(self, *, bot: "CircuitBot") -> None:
        super().__init__(bot=bot)

        self.application = self.get_repository(ApplicationRow)
        self.team = self.get_repository(TeamRow)
        self.create_application = self.get_repository(CreateApplication)
        self.create_team = self.get_repository(CreateTeam)
        self.create_ownership = self.get_repository(CreateOwnership)
        self.create_log = self.get_repository(CreateTransactionLog)
        self.roster_view = self.get_repository(RosterRow)

    def profile(self, team_id: int) -> TeamProfile:
        """Open *team_id*'s profile, touching nothing until a part is asked for."""
        return TeamProfile(self, team_id)

    def application_profile(self, application_id: int) -> ApplicationProfile:
        """Open *application_id*'s profile, touching nothing until a part is asked for."""
        return ApplicationProfile(self, application_id)

    async def get_team(self, team_id: int) -> TeamRow | None:
        """The team with *team_id*, or ``None`` if there's no such team."""
        return await self.team.get_by_pk(team_id)

    async def lineage(self, start_id: int | None) -> list[TeamRow]:
        """The predecessor chain behind *start_id*, oldest first, or ``[]``."""
        chain: list[TeamRow] = []
        seen: set[int] = set()

        while start_id is not None:
            team = await self.get_team(start_id)

            if team is None or team.id in seen:  # guard a broken cycle in the data
                break

            seen.add(team.id)
            chain.append(team)

            start_id = team.previous_team_id

        return list(reversed(chain))

    async def team_from_application(self, application_id: int) -> TeamRow | None:
        """The team approved from *application_id*, or ``None``."""
        teams = await self.team.find_by(application_id=application_id)
        return teams[0] if teams else None

    async def new_application(
        self,
        *,
        name: str,
        owner: int,
        color: int,
        logo: bytes | None = None,
        logo_filename: str | None = None,
        previous_team_id: int | None = None,
    ) -> ApplicationRow:
        """Create *owner*'s pending application.

        The team, ownership, and log rows are all written at approval - a
        denied application leaves nothing behind.  ``color`` becomes the
        team's role color at approval.  The logo is stored as bytes, so
        displays and the emoji never depend on a Discord URL.
        """
        name = validate_team_name(name)
        validate_team_color(color)

        async with self.bot.database.transaction() as conn:
            if previous_team_id is not None:
                await validate_lineage(conn, creator=owner, previous_team_id=previous_team_id)

            # The unique index owns exact matches; this refuses the near ones.
            min_length, max_length = similarity_length_bounds(name)
            claimed = await conn.fetch(
                "SELECT name FROM team_applications "
                "WHERE status IN ('pending', 'approved') AND length(name) BETWEEN $1 AND $2",
                min_length,
                max_length,
            )

            for record in claimed:
                if names_too_similar(name, record["name"]):
                    raise TeamError("That team name is too similar to an existing team.")

            create_application = conn.get_repository(CreateApplication)
            applications = conn.get_repository(ApplicationRow)

            created = await create_application.insert(
                CreateApplication(
                    name=name,
                    owner=owner,
                    color=color,
                    logo=logo,
                    logo_filename=logo_filename,
                    previous_team_id=previous_team_id,
                )
            )

            row = await applications.get_by_pk(created.id)

            if row is None:
                # Written by the insert above on this connection - only a bug gets here.
                raise RuntimeError(f"Inserted application {created.id} could not be read back in the same transaction")

            return row

    async def pending_applications(self) -> list[ApplicationRow]:
        """Every pending application, oldest first - the approver's queue."""
        return await self.application.find_by("created_at", "id", status="pending")

    async def find_application_by_owner(self, owner: int) -> ApplicationRow | None:
        """*owner*'s live application - pending or approved - or ``None``.

        One live application per owner is the schema's rule, so this answers
        both "already applied" and "already owns a team" with one read.
        """
        rows = await self.application.find_by(owner=owner, status=("pending", "approved"))

        return rows[0] if rows else None

    async def find_application_by_team_name(self, name: str) -> ApplicationRow | None:
        """The pending application named *name*, case-insensitively, or ``None``.

        The unique index keys the lowercased name, and the repository cannot
        express a function call, so this read stays raw.
        """
        rows = self.application.from_records(
            await self.bot.database.fetch(
                "SELECT * FROM team_applications WHERE lower(name) = lower($1) AND status = 'pending'", name
            )
        )

        return rows[0] if rows else None

    async def find_application_by_id(self, application_id: int) -> ApplicationRow | None:
        """The application with *application_id*, whatever its status, or ``None``.

        Callers that need "still pending" check the status themselves, so a
        stale press can tell "gone" apart from "already decided".
        """
        rows = await self.application.find_by(id=application_id)

        return rows[0] if rows else None

    async def deny_application(self, application: ApplicationRow, approver_id: int) -> ApplicationRow | None:
        """Refuse *application*, freeing its name and owner slot for a resubmission.

        Conditional on the row still being ``pending`` - ``None`` means a
        concurrent approve won.  *approver_id* is kept for the card's
        decided line.
        """
        record = await self.bot.database.fetchrow(
            "UPDATE team_applications SET status = 'denied', decided_at = now(), decided_by = $2, updated_at = now() "
            "WHERE id = $1 AND status = 'pending' RETURNING *",
            application.id,
            approver_id,
        )

        return self.application.from_record(record)

    async def approve_application(
        self, application: ApplicationRow, approver_id: int
    ) -> tuple[TeamRow, ApplicationRow] | None:
        """Approve *application*: ensure its Discord role and emoji, then bring the team into existence."""
        if application.status != "pending":
            raise TeamError("That application is no longer pending.")

        guild = self.bot.get_guild(self.bot.config.guild_id)

        if guild is None:
            raise TeamError("The league guild isn't available right now - try again later.")

        role = await guild.create_role(name=application.name, color=discord.Color(application.color))
        emoji: discord.Emoji | None = None

        try:
            if application.logo is not None:
                emoji_name = emoji_name_for(application.name, application.id)

                async with context(
                    "while creating the team emoji",
                    team=application.name,
                    emoji=emoji_name,
                ):
                    emoji = await guild.create_custom_emoji(name=emoji_name, image=application.logo)

            decided = await self.approve_write(application, role, emoji, approver_id)
        except Exception:
            await self.cleanup_created(role, emoji)
            raise

        if decided is None:
            await self.cleanup_created(role, emoji)

        return decided

    async def approve_write(
        self,
        application: ApplicationRow,
        role: discord.Role,
        emoji: discord.Emoji | None,
        approver_id: int,
    ) -> tuple[TeamRow, ApplicationRow] | None:
        """The database side of an approval: flip the application, then create the team and its ownership.

        All three writes share one transaction, and the flip is conditional
        on the application still being ``pending`` - ``None`` means a
        concurrent decision won.  The updated application comes back, since
        its ``decided_by`` is what the follow-ups display.
        """
        async with self.bot.database.transaction() as conn:
            record = await conn.fetchrow(
                "UPDATE team_applications SET status = 'approved', decided_at = now(), decided_by = $2, updated_at = now() "
                "WHERE id = $1 AND status = 'pending' RETURNING *",
                application.id,
                approver_id,
            )

            if record is None:
                return None

            decided = conn.get_repository(ApplicationRow).from_record(record)

            create_team = conn.get_repository(CreateTeam)
            create_ownership = conn.get_repository(CreateOwnership)
            teams = conn.get_repository(TeamRow)

            created = await create_team.insert(
                CreateTeam(
                    name=application.name,
                    application_id=application.id,
                    role_snowflake=role.id,
                    emoji_snowflake=emoji.id if emoji is not None else None,
                    logo=application.logo,
                    logo_filename=application.logo_filename,
                    color=application.color,
                    previous_team_id=application.previous_team_id,
                )
            )

            team = await teams.get_by_pk(created.id)

            if team is None:
                # Written by the insert above on this connection - only a bug gets here.
                raise RuntimeError(f"Inserted team {created.id} could not be read back in the same transaction")

            await create_ownership.insert(CreateOwnership(team_id=team.id, player=application.owner))

            return team, decided

    async def cleanup_created(
        self,
        role: discord.Role,
        emoji: discord.Emoji | None,
    ) -> None:
        """Take back down what this approval attempt created, never raising.

        Nothing is reused, so the role and emoji are always this attempt's
        own and always safe to delete.
        """
        if emoji is not None:
            async with context("deleting emoji", suppress=(discord.HTTPException,), emoji=emoji.id):
                await emoji.delete()

        async with context("deleting role", suppress=(discord.HTTPException,), role=role.id):
            await role.delete()

    async def role_for(self, team: TeamRow) -> discord.Role | None:
        """The team's Discord role, or ``None`` - one deleted by hand or owned by Discord is unlinked, not repaired.

        The unlink only happens when Discord confirms the deletion; a fetch
        failure leaves the snowflake alone.
        """
        if team.role_snowflake is None:
            return None

        guild = self.bot.get_guild(self.bot.config.guild_id)

        if guild is None:
            logger.warning("Could not resolve role for team %d: guild %d not found", team.id, self.bot.config.guild_id)
            return None

        role = guild.get_role(team.role_snowflake)

        if role is None:
            try:
                role = await guild.fetch_role(team.role_snowflake)
            except discord.NotFound:
                pass
            except discord.HTTPException as e:
                logger.warning("Could not fetch role %d for team %d: %s", team.role_snowflake, team.id, e)
                return None

        if role is None:
            logger.info("Team %d role %d was deleted on Discord, unlinking", team.id, team.role_snowflake)
            await self.team.update(team, role_snowflake=None)
            return None

        if is_managed_role(role):
            logger.info("Team %d role %d is Discord-managed, unlinking", team.id, team.role_snowflake)
            await self.team.update(team, role_snowflake=None)
            return None

        return role

    async def emoji_for(self, team: TeamRow) -> discord.Emoji | None:
        """The team's Discord emoji, or ``None`` - one deleted by hand is unlinked, not repaired."""
        if team.emoji_snowflake is None:
            return None

        guild = self.bot.get_guild(self.bot.config.guild_id)

        if guild is None:
            logger.warning("Could not resolve emoji for team %d: guild %d not found", team.id, self.bot.config.guild_id)
            return None

        emoji = guild.get_emoji(team.emoji_snowflake)

        if emoji is None:
            try:
                emoji = await guild.fetch_emoji(team.emoji_snowflake)
            except discord.NotFound:
                pass
            except discord.HTTPException as e:
                logger.warning("Could not fetch emoji %d for team %d: %s", team.emoji_snowflake, team.id, e)
                return None

        if emoji is None:
            logger.info("Team %d emoji %d was deleted on Discord, unlinking", team.id, team.emoji_snowflake)
            await self.team.update(team, emoji_snowflake=None)
            return None

        return emoji

    async def previous_teams_for(self, player: int) -> list[TeamRow]:
        """The inactive teams *player* may link as history - ones they owned or coached.

        Feeds the ``previous_team`` autocomplete.
        """
        return self.team.from_records(
            await self.bot.database.fetch(
                "SELECT DISTINCT t.* FROM teams t "
                "WHERE t.status = 'inactive' AND ("
                "  EXISTS (SELECT 1 FROM transaction_log l "
                "          WHERE (l.from_team_id = t.id OR l.to_team_id = t.id) "
                "            AND l.player = $1 AND l.role = 'coach') "
                "  OR EXISTS (SELECT 1 FROM team_ownership o WHERE o.team_id = t.id AND o.player = $1)"
                ") "
                "ORDER BY t.id DESC",
                player,
            )
        )

    async def update_application(self, application: ApplicationRow, **fields: Any) -> ApplicationRow | None:
        """Partially update *application*'s row, or return ``None`` if the row is gone.

        The one update door into applications: ``request_message_snowflake``
        comes through it, so commands stay on the service instead of
        reaching into its repository.
        """
        return await self.application.update(application, **fields)


async def validate_lineage(conn: DatabaseConnection, *, creator: int, previous_team_id: int) -> None:
    """Refuse a lineage link the rules don't allow.

    The previous team must be inactive with no successor yet, and *creator*
    must have owned or coached it.
    """
    teams = conn.get_repository(TeamRow)

    previous = teams.from_record(await conn.fetchrow("SELECT * FROM teams WHERE id = $1", previous_team_id))

    if previous is None:
        raise TeamError("That team doesn't exist.")

    if previous.status != "inactive":
        raise TeamError("You can only link the history of an inactive team.")

    successor = await conn.fetchval("SELECT 1 FROM teams WHERE previous_team_id = $1 LIMIT 1", previous_team_id)

    if successor is not None:
        raise TeamError("That team already has a successor.")

    eligible = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM transaction_log "
        "WHERE player = $1 AND role = 'coach' AND (from_team_id = $2 OR to_team_id = $2)) "
        "OR EXISTS (SELECT 1 FROM team_ownership WHERE player = $1 AND team_id = $2)",
        creator,
        previous_team_id,
    )

    if not eligible:
        raise TeamError("You must have owned or coached that team to claim its history.")
