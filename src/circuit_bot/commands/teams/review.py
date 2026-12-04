"""The approver-facing half of the team commands: the pending queue and its decisions.

The decision flow and the card's buttons live in the teams module's views.
"""

import asyncio

import discord
from discord import ui
from discord.app_commands import Choice, describe
from discord.ext import commands

from ...core import (
    CircuitBot,
    CircuitGroup,
    Color,
    CommonEmojis,
    DeferOptions,
    Interaction,
    InteractionOptions,
    LayoutBuilder,
    approver_only,
    autocomplete,
)
from ...modules import ApplicationRow, TeamReviewFlow, TeamRow, TeamService


async def pending_names_autocomplete(interaction: Interaction, current: str) -> list[Choice[str]]:
    current = current.lower()

    service = interaction.client.get_service(TeamService)
    applications = await service.pending_applications()

    return [Choice(name=a.name, value=a.name) for a in applications if current in a.name.lower()][:25]


class TeamReview(commands.Cog):
    """The approver's commands - the decision flow lives in the teams module's views."""

    pending = CircuitGroup(name="pending", description="Pending things.", guild_only=True)
    approve = CircuitGroup(name="approve", description="Approve something.", guild_only=True)
    deny = CircuitGroup(name="deny", description="Deny something.", guild_only=True)

    def __init__(self, bot: CircuitBot):
        self.bot = bot

    @pending.command(
        name="teams",
        description="List every pending team application.",
        extras={"options": InteractionOptions(defer=DeferOptions(defer=True, ephemeral=True))},
    )
    @approver_only()
    async def pending_teams(self, interaction: Interaction):
        """The approver's queue: every pending application, oldest first."""
        team_service = self.bot.get_service(TeamService)
        applications = await team_service.pending_applications()

        if not applications:
            return await interaction.failure(f"{CommonEmojis.FAIL} **There are no pending team applications.**")

        # Walk each distinct predecessor's lineage in parallel, so the queue
        # costs the longest chain instead of the sum of them.
        predecessor_ids = {
            application.previous_team_id
            for application in applications[:10]
            if application.previous_team_id is not None
        }

        lineages = await asyncio.gather(*(team_service.lineage(team_id) for team_id in predecessor_ids))
        previous_teams: dict[int, list[TeamRow]] = dict(zip(predecessor_ids, lineages, strict=True))

        layout = LayoutBuilder().container(accent_color=Color.circuit_blue())
        layout.text(f"## {len(applications)} Pending Team Application{'' if len(applications) == 1 else 's'}")
        layout.separator()

        # The oldest 10 come first; the channel itself holds the rest.
        # Ten also fits every logo under Discord's 10-attachments-per-message cap.
        files: list[discord.File] = []
        shown = applications[:10]

        for i, application in enumerate(shown):
            value = (
                f"**Name:** `{application.name}`\n"
                f"**Owner:** <@{application.owner}> • `{application.owner}`\n"
                f"**Color:** `#{application.color:06X}`\n"
            )

            if application.previous_team_id and (previous := previous_teams.get(application.previous_team_id)):
                names = " -> ".join(f"`{team.name}`" for team in previous)
                label = "Previous team" if len(previous) == 1 else "Previous teams"
                value += f"**{label}:** {names}\n"

            submitted = discord.utils.format_dt(application.created_at, style="R")

            if application.request_message_snowflake is not None:
                url = (
                    f"https://discord.com/channels/{self.bot.config.guild_id}/"
                    f"{self.bot.config.league.pending_teams_channel_id}/{application.request_message_snowflake}"
                )
                value += f"\n[Request]({url}) | {submitted}"
            else:
                value += f"\n{submitted}"

            app_profile = team_service.application_profile(application.id)
            app_profile.set_part(ApplicationRow, application)
            file = await app_profile.logo_file()

            if file is not None:
                files.append(file)
                section = layout.section().text(value)
                section.accessory(ui.Thumbnail(file))
                section.done()
            else:
                layout.text(value)

            if i < len(shown) - 1:
                layout.separator()

        if len(applications) > 10:
            layout.text(f"-# {len(applications) - 10} more pending in the pending-teams channel")

        await interaction.respond(view=layout, files=files, ephemeral=True)

    @approve.command(
        name="team",
        description="Approve a pending team application.",
        extras={"options": InteractionOptions(defer=DeferOptions(defer=True, ephemeral=True))},
    )
    @describe(name="The pending application's team name.")
    @autocomplete(name=pending_names_autocomplete)
    @approver_only()
    async def approve_team(self, interaction: Interaction, name: str):
        """Approve a pending application: the team, its role, and its logo come into existence."""
        team_service = self.bot.get_service(TeamService)

        application = await team_service.find_application_by_team_name(name)

        if application is None:
            return await interaction.failure(f"{CommonEmojis.FAIL} **No pending application named `{name}`.**")

        await self.bot.get_service(TeamReviewFlow).approve(interaction, application)

    @deny.command(
        name="team",
        description="Deny a pending team application.",
        extras={"options": InteractionOptions(defer=DeferOptions(defer=True, ephemeral=True))},
    )
    @describe(
        name="The pending application's team name.",
        reason="Why the application is being denied. Sent to the owner.",
    )
    @autocomplete(name=pending_names_autocomplete)
    @approver_only()
    async def deny_team(self, interaction: Interaction, name: str, reason: str | None = None):
        """Deny a pending application, freeing the name and the owner's slot."""
        team_service = self.bot.get_service(TeamService)

        application = await team_service.find_application_by_team_name(name)

        if application is None:
            return await interaction.failure(f"{CommonEmojis.FAIL} **No pending application named `{name}`.**")

        await self.bot.get_service(TeamReviewFlow).deny(interaction, application, reason)


async def setup(bot: CircuitBot):
    await bot.add_cog(TeamReview(bot))
