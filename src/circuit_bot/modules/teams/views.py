"""The review UI: the pending card, the decision replies, and the flow that drives them."""

import re
from typing import TYPE_CHECKING, Self

import discord
from discord import ui

from ...core import (
    BaseItem,
    BaseModal,
    CheckFailure,
    CheckType,
    Color,
    CommonEmojis,
    DeferOptions,
    Interaction,
    InteractionOptions,
    LayoutBuilder,
    context,
    get_logger,
    is_approver,
    is_developer,
    view_interaction_check,
)
from ...core.service import Service
from ..players.service import PlayerService
from .models import ApplicationRow, TeamRow
from .profile import ApplicationProfile
from .service import TeamService

if TYPE_CHECKING:
    from ...core.bluerobot import CircuitBot

__all__ = (
    "ApproveTeamButton",
    "DecisionCheck",
    "DenyReasonModal",
    "DenyTeamButton",
    "TeamReviewFlow",
    "decision_layout",
    "request_layout",
)

logger = get_logger("teams_review_views")


async def request_layout(profile: ApplicationProfile, *, decided: bool = False) -> discord.ui.LayoutView | None:
    """The pending-teams queue card for *profile*'s application.

    With *decided*, the card drops its buttons and shows the decision
    accent and line, derived from the row.  Without it the card is the
    pending request with the decision buttons.  ``None`` means the
    application is gone.
    """
    application = await profile.application()

    if application is None:
        return None

    previous_teams = await profile.lineage()
    logo = await profile.logo_file()

    details = (
        f"**Name:** `{application.name}`\n"
        f"**Owner:** <@{application.owner}> • `{application.owner}`\n"
        f"**Color:** `#{application.color:06X}`\n"
        f"**Logo:** `{'see image on right' if logo is not None else 'no logo'}`\n"
    )

    if previous_teams:
        names = " -> ".join(f"`{team.name}`" for team in previous_teams)
        label = "Previous team" if len(previous_teams) == 1 else "Previous teams"
        details += f"**{label}:** {names}\n"

    if decided:
        approved = application.status == "approved"
        accent = Color.brand_green() if approved else Color.brand_red()
        prefix = CommonEmojis.SUCCESS if approved else CommonEmojis.FAIL
        line = "Approved" if approved else "Denied"

        if application.decided_by:
            line += f" by <@{application.decided_by}> • {application.decided_by}"

        footer = f"-# {prefix} {line}"
    else:
        accent = Color(application.color)
        footer = "-# Use the buttons below to decide, or use /approve team or /deny team"

    layout = LayoutBuilder().container(accent_color=accent)
    layout.text(f"## Application {application.id}")
    layout.separator()

    if logo is not None:
        section = layout.section().text(details)
        section.accessory(ui.Thumbnail(logo))
        section.done()
    else:
        layout.text(details)

    layout.separator()
    layout.text(footer)

    if not decided:
        # A decided card drops the buttons, so a press on a stale copy of
        # the pending card just hits an already-decided application.
        layout.action_row().add(ApproveTeamButton(application.id)).add(DenyTeamButton(application.id)).done()

    return layout.done()


async def decision_layout(profile: ApplicationProfile, *, reason: str | None = None) -> discord.ui.LayoutView | None:
    """The approver's reply for a decision: the new team on approve, the reason on deny.

    The title and the closing line echo the decided card: the application
    id up top, the approver below.  ``None`` means the application is gone.
    """
    application = await profile.application()

    if application is None:
        return None

    team_profile = await profile.team_profile()

    if team_profile is not None:
        team = await team_profile.team()
        emoji = await team_profile.emoji()
    else:
        team, emoji = None, None

    logo = await profile.logo_file()

    if team is not None:
        title = f"# Approved Application {application.id}"
        accent = Color.brand_green()
        details = f"**Name:** `{application.name}`\n**Team ID:** `{team.id}`\n"

        if team.role_snowflake is not None:
            details += f"**Role:** <@&{team.role_snowflake}>\n"

        details += f"**Emoji:** {emoji if emoji is not None else '`no logo`'}\n"
        details += f"**Owner:** <@{application.owner}>\n"

        line = f"{CommonEmojis.SUCCESS} Approved by <@{application.decided_by}> • `{application.decided_by}`"
    else:
        title = f"# Denied Application {application.id}"
        accent = Color.brand_red()
        details = (
            f"**Name:** `{application.name}`\n"
            f"**Owner:** <@{application.owner}>\n"
            f"**Color:** `#{application.color:06X}`\n"
        )

        if reason:
            details += f"**Reason:** {reason}\n"

        line = f"{CommonEmojis.FAIL} Denied by <@{application.decided_by}> • `{application.decided_by}`"

    layout = LayoutBuilder().container(accent_color=accent)
    layout.text(title)
    layout.separator()

    if logo is not None:
        section = layout.section().text(details)
        section.accessory(ui.Thumbnail(logo))
        section.done()
    else:
        layout.text(details)

    layout.separator()
    layout.text(f"-# {line}")

    return layout.done()


class DecisionCheck:
    """The approver check shared by the card's decision buttons."""

    @view_interaction_check
    async def approver_check(self, interaction: Interaction) -> bool:
        # Mirror of approver_only, run manually because buttons skip command checks.
        if is_developer(interaction.user) or is_approver(interaction.guild, interaction.user):
            return True
        raise CheckFailure(CheckType.APPROVER)


class ApproveTeamButton(DecisionCheck, BaseItem[ui.Button], template=r"team:approve:(\d+)"):
    """The card's approve button: run the approval and mark the card."""

    def __init__(self, application_id: int):
        button = ui.Button(
            label="Approve",
            style=discord.ButtonStyle.success,
            custom_id=f"team:approve:{application_id}",
        )
        # Approval creates roles and emojis, so the reply is deferred.
        super().__init__(button, options=InteractionOptions(defer=DeferOptions(defer=True, ephemeral=True)))
        self.application_id = application_id

    @classmethod
    async def build(cls, interaction: Interaction, item: ui.Item, match: re.Match[str]) -> Self:
        return cls(int(match.group(1)))

    async def callback(self, interaction: Interaction) -> None:
        flow = interaction.client.get_service(TeamReviewFlow)
        service = interaction.client.get_service(TeamService)
        application = await service.find_application_by_id(self.application_id)

        if application is None:
            return await interaction.failure(f"{CommonEmojis.FAIL} **This application no longer exists.**")

        if application.status != "pending":
            return await flow.already_decided(interaction, application)

        await flow.approve(interaction, application)


class DenyTeamButton(DecisionCheck, BaseItem[ui.Button], template=r"team:deny:(\d+)"):
    """The card's deny button: ask for a reason, then run the denial."""

    def __init__(self, application_id: int):
        button = ui.Button(
            label="Deny",
            style=discord.ButtonStyle.danger,
            custom_id=f"team:deny:{application_id}",
        )
        super().__init__(button, options=InteractionOptions(is_modal_response=True))
        self.application_id = application_id

    @classmethod
    async def build(cls, interaction: Interaction, item: ui.Item, match: re.Match[str]) -> Self:
        return cls(int(match.group(1)))

    async def callback(self, interaction: Interaction) -> None:
        await interaction.response.send_modal(DenyReasonModal(self.application_id))


class DenyReasonModal(DecisionCheck, BaseModal, title="Deny application"):
    modal_source = "team-denial"

    reason = ui.TextInput(
        label="Reason (optional)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1000,
        placeholder="Why the application is being denied",
    )

    def __init__(self, application_id: int):
        super().__init__()
        self.application_id = application_id

    async def handle_submit(self, interaction: Interaction) -> None:
        flow = interaction.client.get_service(TeamReviewFlow)
        service = interaction.client.get_service(TeamService)
        application = await service.find_application_by_id(self.application_id)

        if application is None:
            return await interaction.failure(f"{CommonEmojis.FAIL} **This application no longer exists.**")

        if application.status != "pending":
            return await flow.already_decided(interaction, application)

        reason = self.reason.value.strip() or None
        await flow.deny(interaction, application, reason)


class TeamReviewFlow(Service):
    """The decision flow the card's buttons and the approver's commands share.

    The follow-ups run in the background, so a closed DM or a deleted
    message can't undo a decision that has already landed.
    """

    def __init__(self, *, bot: "CircuitBot") -> None:
        super().__init__(bot=bot)

    async def approve(self, interaction: Interaction, application: ApplicationRow) -> None:
        """Approve *application* and reply to the approver, or report a concurrent decision."""
        service = self.bot.get_service(TeamService)

        decided = await service.approve_application(application, interaction.user.id)

        if decided is None:
            # The decision committed between the read and the write.
            fresh = await service.find_application_by_id(application.id)

            if fresh is not None:
                return await self.already_decided(interaction, fresh)

            return await interaction.failure(f"{CommonEmojis.FAIL} **This application no longer exists.**")

        team, application = decided

        logger.create_logged_task(self.announce(team, application), name=f"announce-team-{team.id}")
        logger.create_logged_task(self.dm_owner(team, application), name=f"dm-owner-{team.id}")
        logger.create_logged_task(self.mark_decision(application), name=f"mark-request-{team.id}")

        profile = service.application_profile(application.id)
        profile.set_part(ApplicationRow, application)
        profile.set_part(TeamRow, team)

        file = await profile.logo_file()
        layout = await decision_layout(profile)

        if layout is None:
            return await interaction.failure(f"{CommonEmojis.FAIL} **This application no longer exists.**")

        await interaction.respond(
            view=layout,
            files=[file] if file is not None else None,
            ephemeral=True,
        )

    async def deny(self, interaction: Interaction, application: ApplicationRow, reason: str | None) -> None:
        """Deny *application* with *reason* and reply to the approver, or report a concurrent decision."""
        service = self.bot.get_service(TeamService)

        decided = await service.deny_application(application, interaction.user.id)

        if decided is None:
            # The decision committed between the read and the write.
            fresh = await service.find_application_by_id(application.id)

            if fresh is not None:
                return await self.already_decided(interaction, fresh)

            return await interaction.failure(f"{CommonEmojis.FAIL} **This application no longer exists.**")

        # The decided row carries decided_by, which the DM and the card name.
        logger.create_logged_task(self.dm_denial(decided, reason), name=f"dm-denial-{application.id}")
        logger.create_logged_task(self.mark_decision(decided), name=f"mark-denial-{application.id}")

        profile = service.application_profile(decided.id)
        profile.set_part(ApplicationRow, decided)

        file = await profile.logo_file()
        layout = await decision_layout(profile, reason=reason)

        if layout is None:
            return await interaction.failure(f"{CommonEmojis.FAIL} **This application no longer exists.**")

        await interaction.respond(
            view=layout,
            files=[file] if file is not None else None,
            ephemeral=True,
        )

    async def already_decided(self, interaction: Interaction, application: ApplicationRow) -> None:
        """Tell the presser who decided *application* and retry its card update.

        A press only reaches here while the card still shows its buttons, so
        the decision update either failed or hasn't run yet.
        """
        if application.status == "approved":
            logger.create_logged_task(self.mark_decision(application), name=f"remark-request-{application.id}")

            if application.decided_by:
                return await interaction.failure(
                    f"{CommonEmojis.FAIL} **`{application.name}` has already been approved by <@{application.decided_by}>.**"
                )
            else:
                return await interaction.failure(
                    f"{CommonEmojis.FAIL} **`{application.name}` has already been approved.**"
                )

        if application.status == "denied":
            logger.create_logged_task(self.mark_decision(application), name=f"remark-request-{application.id}")

            if application.decided_by:
                return await interaction.failure(
                    f"{CommonEmojis.FAIL} **`{application.name}` has already been denied by <@{application.decided_by}>.**"
                )
            else:
                return await interaction.failure(
                    f"{CommonEmojis.FAIL} **`{application.name}` has already been denied.**"
                )

        return await interaction.failure(f"{CommonEmojis.FAIL} **`{application.name}` has already been decided.**")

    async def announce(self, team: TeamRow, application: ApplicationRow) -> None:
        """Post the approval announcement to the new-teams channel - the public record."""
        channel = self.bot.get_channel(self.bot.config.league.new_teams_channel_id)

        if not isinstance(channel, discord.TextChannel):
            logger.warning(
                "Could not announce team %d: channel %d not found",
                team.id,
                self.bot.config.league.new_teams_channel_id,
            )
            return

        team_profile = self.bot.get_service(TeamService).profile(team.id)
        team_profile.set_part(TeamRow, team)
        emoji = await team_profile.emoji()

        title = f"# {emoji} {team.name}" if emoji is not None else f"# {team.name}"
        details = (
            f"**Owner:** <@{application.owner}>\n"
            f"**Approved by:** <@{application.decided_by}>\n"
            f"**Color:** `#{application.color:06X}`\n"
            f"**Emoji:** {emoji if emoji is not None else '`no logo`'}\n"
        )

        layout = LayoutBuilder().container(accent_color=Color(application.color))
        layout.text(title)
        layout.separator()

        team_service = self.bot.get_service(TeamService)

        app_profile = team_service.application_profile(application.id)
        app_profile.set_part(ApplicationRow, application)

        file = await app_profile.logo_file()

        if file is not None:
            section = layout.section().text(details)
            section.accessory(ui.Thumbnail(file))
            section.done()
        else:
            layout.text(details)

        layout.separator()
        layout.text(f"-# Team ID: {team.id}")

        if file:
            await channel.send(view=layout.done(), files=[file])
        else:
            await channel.send(view=layout.done())

    async def dm_owner(self, team: TeamRow, application: ApplicationRow) -> None:
        """DM the new owner the decision, the same layout the approver saw."""
        owner = await self.bot.get_service(PlayerService).member(snowflake=application.owner)

        if owner is None:
            logger.warning("Could not DM owner %d of team %d: not in guild", application.owner, team.id)
            return

        service = self.bot.get_service(TeamService)

        profile = service.application_profile(application.id)
        profile.set_part(ApplicationRow, application)
        profile.set_part(TeamRow, team)

        layout = await decision_layout(profile)

        if layout is None:
            logger.warning(
                "Could not DM owner %d of team %d: application %d gone", application.owner, team.id, application.id
            )
            return

        file = await profile.logo_file()

        if file:
            await owner.send(view=layout, files=[file])
        else:
            await owner.send(view=layout)

    async def dm_denial(self, application: ApplicationRow, reason: str | None) -> None:
        """DM the owner the denial, the same layout the approver saw."""
        owner = await self.bot.get_service(PlayerService).member(snowflake=application.owner)

        if owner is None:
            logger.warning("Could not DM owner %d about denial: not in guild", application.owner)
            return

        profile = self.bot.get_service(TeamService).application_profile(application.id)
        profile.set_part(ApplicationRow, application)

        layout = await decision_layout(profile, reason=reason)

        if layout is None:
            logger.warning("Could not DM owner %d about denial: application %d gone", application.owner, application.id)
            return

        file = await profile.logo_file()

        if file:
            await owner.send(view=layout, files=[file])
        else:
            await owner.send(view=layout)

    async def mark_decision(self, application: ApplicationRow) -> None:
        """Update the request card in the pending-teams channel with the decision.

        The card is a layout, so it is rebuilt from the application row -
        the accent and decision line follow the row's status - instead of
        being mutated in place.
        """
        if application.request_message_snowflake is None:
            return

        channel = self.bot.get_channel(self.bot.config.league.pending_teams_channel_id)

        if not isinstance(channel, discord.TextChannel):
            logger.warning(
                "Could not update request card for application %d: channel %d not found",
                application.id,
                self.bot.config.league.pending_teams_channel_id,
            )
            return

        async with context("while fetching the team request", application=application.id):
            message = await channel.fetch_message(application.request_message_snowflake)

        profile = self.bot.get_service(TeamService).application_profile(application.id)
        profile.set_part(ApplicationRow, application)

        layout = await request_layout(profile, decided=True)

        if layout is None:
            return

        file = await profile.logo_file()

        async with context("while updating the team request", application=application.id):
            if file is not None:
                await message.edit(view=layout, attachments=[file])
            else:
                await message.edit(view=layout)

    async def post_request_card(self, profile: ApplicationProfile) -> None:
        """Post *profile*'s application queue card and remember the message on the row.

        Runs detached from the command, so a missing channel or a failed
        send leaves the application without a queue handle instead of
        failing the registration that already wrote it.
        """
        application = await profile.application()

        if application is None:
            return

        channel = self.bot.get_channel(self.bot.config.league.pending_teams_channel_id)

        if not isinstance(channel, discord.TextChannel):
            logger.warning(
                "Could not post application %d: channel %d not found",
                application.id,
                self.bot.config.league.pending_teams_channel_id,
            )
            return

        logo = await profile.logo_file()
        layout = await request_layout(profile)

        if layout is None:
            return

        if logo is None:
            request_message = await channel.send(view=layout)
        else:
            request_message = await channel.send(view=layout, file=logo)

        await self.bot.get_service(TeamService).update_application(
            application,
            request_message_snowflake=request_message.id,
        )
