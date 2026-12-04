from datetime import timedelta

import discord
from discord.app_commands import describe
from discord.ext import commands

from ..core import (
    CircuitBot,
    CircuitGroup,
    Color,
    CommonEmojis,
    DeferOptions,
    Interaction,
    InteractionOptions,
    RobloxError,
    developer_only,
    get_logger,
    shared_cooldown,
)
from ..modules import (
    PlayerService,
    RenameRolledBack,
    RobloxAccountTaken,
    UnknownRobloxUser,
    roblox,
)

logger = get_logger("force")


class Force(commands.Cog):
    def __init__(self, bot: CircuitBot):
        self.bot = bot

    force = CircuitGroup(name="force", description="Developer-only utilities.", guild_only=True)
    # roblox_group, not roblox, so the roblox toolkit imported above keeps the plain name.
    roblox_group = CircuitGroup(
        parent=force, name="roblox", description="Force changes to a player's linked Roblox account.", guild_only=True
    )
    bloxlink = CircuitGroup(
        parent=force,
        name="bloxlink",
        description="Update a player's linked account from Bloxlink's records.",
        guild_only=True,
    )

    @roblox_group.command(
        name="update",
        description="Set a player's linked Roblox account.",
        extras={"options": InteractionOptions(defer=DeferOptions(defer=True, ephemeral=True))},
    )
    @describe(member="The member to update", roblox_id="The Roblox ID to link")
    @developer_only()
    @shared_cooldown("roblox", limit=1, duration=timedelta(minutes=1))
    async def roblox_update(self, interaction: Interaction, member: discord.Member, roblox_id: int):
        """Set a player's linked Roblox account."""
        service = self.bot.get_service(PlayerService)
        cooldowns = interaction.cooldowns

        # The spend reserves the quota before the write, so a refusal after
        # the Roblox call still consumes the shared slot.
        await cooldowns.roblox.spend()

        try:
            rblx, previous_roblox_id = await service.force_link(member, roblox_id)
        except UnknownRobloxUser:
            return await interaction.failure(f"{CommonEmojis.FAIL} **No Roblox user exists with id `{roblox_id}`.**")
        except RobloxAccountTaken as e:
            owner = member.guild.get_member(e.owner_snowflake)
            owner_text = owner.mention if owner is not None else f"`{e.owner_snowflake}`"

            return await interaction.failure(
                f"{CommonEmojis.FAIL} **Roblox account `{roblox_id}` is already linked to {owner_text}.**"
            )
        except RenameRolledBack as e:
            # The link rolled back, so give the attempt back too.
            await cooldowns.roblox.refund()

            return await interaction.failure(
                f"{CommonEmojis.FAIL} **I couldn't rename {member.mention}, so I reverted the link.** ({e})"
            )

        profile = service.profile(member)
        headshot = await profile.roblox.get_headshot()
        invoker = interaction.require_member()

        embed = roblox.build_embed(
            "Member Force-Linked",
            member,
            Color.brand_green(),
            rblx,
            roblox_id,
            headshot,
            previous_roblox_id=previous_roblox_id,
            enforcer=invoker,
        )
        logger.create_logged_task(roblox.send_log(self.bot, member.guild, embed), name=f"link-log-{member.id}")

        await interaction.success(
            f"{CommonEmojis.SUCCESS} **Linked {member.mention} to `{rblx.username}` (`{roblox_id}`).**"
        )

    @roblox_group.command(
        name="unlink",
        description="Drop a player's linked Roblox account.",
        extras={"options": InteractionOptions(defer=DeferOptions(defer=True, ephemeral=True))},
    )
    @describe(member="The member to update")
    @developer_only()
    async def roblox_unlink(self, interaction: Interaction, member: discord.Member):
        service = self.bot.get_service(PlayerService)
        profile = service.profile(member)
        player = await profile.player()

        if player is None:
            return await interaction.failure(f"{CommonEmojis.FAIL} **No player row exists for {member.mention}.**")

        if player.roblox_id is None:
            return await interaction.failure(
                f"{CommonEmojis.FAIL} **{member.mention} isn't linked to a Roblox account.**"
            )

        previous_roblox_id = player.roblox_id

        # The removed account's profile, for the audit embed - a failure only
        # leaves the embed thinner, it can't fail the command.
        try:
            rblx = await profile.roblox.user()
        except RobloxError as e:
            logger.warning("Could not fetch Roblox user %d before unlinking: %s", previous_roblox_id, e)
            rblx = None

        headshot = await profile.roblox.get_headshot()

        await profile.unlink_roblox()

        # The reset is part of the unlink: a Discord failure re-links the
        # account, so the member never keeps a nickname for a removed link.
        try:
            await profile.reset_nickname()
        except discord.HTTPException as e:
            await profile.link_roblox(previous_roblox_id)

            return await interaction.failure(
                f"{CommonEmojis.FAIL} **I couldn't reset the nickname, so I reverted the unlink.** ({e})"
            )

        invoker = interaction.require_member()

        embed = roblox.build_embed(
            "Member Forcibly Unlinked",
            member,
            Color.brand_red(),
            rblx,
            previous_roblox_id,
            headshot,
            field_title="Removed Roblox",
            enforcer=invoker,
        )
        logger.create_logged_task(roblox.send_log(self.bot, member.guild, embed), name=f"link-log-{member.id}")
        await interaction.success(f"{CommonEmojis.SUCCESS} **Unlinked {member.mention} from `{previous_roblox_id}`.**")

    @bloxlink.command(
        name="update",
        description="Update a player's linked Roblox account from Bloxlink's records.",
        extras={"options": InteractionOptions(defer=DeferOptions(defer=True, ephemeral=True))},
    )
    @describe(member="The member to update")
    @developer_only()
    @shared_cooldown("bloxlink", limit=1, duration=timedelta(minutes=1))
    @shared_cooldown("roblox", limit=1, duration=timedelta(minutes=1))
    async def bloxlink_update(self, interaction: Interaction, member: discord.Member):
        """Update a player's linked account from Bloxlink's records."""
        service = self.bot.get_service(PlayerService)
        cooldowns = interaction.cooldowns

        resolved = await self.bot.bloxlink.resolve_roblox_id(member.guild.id, member.id)
        await cooldowns.bloxlink.spend()

        if resolved is None:
            return await interaction.failure(
                f"{CommonEmojis.FAIL} **{member.mention} isn't verified through Bloxlink.**"
            )

        # The spend reserves the quota before the write, so a refusal after
        # the Roblox call still consumes the shared slot.
        await cooldowns.roblox.spend()

        try:
            rblx, previous_roblox_id = await service.force_link(member, resolved)
        except UnknownRobloxUser:
            return await interaction.failure(f"{CommonEmojis.FAIL} **No Roblox user exists with id `{resolved}`.**")
        except RobloxAccountTaken as e:
            owner = member.guild.get_member(e.owner_snowflake)
            owner_text = owner.mention if owner is not None else f"`{e.owner_snowflake}`"

            return await interaction.failure(
                f"{CommonEmojis.FAIL} **Roblox account `{resolved}` is already linked to {owner_text}.**"
            )
        except RenameRolledBack as e:
            # The link rolled back, so give the attempts back too.
            await cooldowns.roblox.refund()
            await cooldowns.bloxlink.refund()

            return await interaction.failure(
                f"{CommonEmojis.FAIL} **I couldn't rename {member.mention}, so I reverted the link.** ({e})"
            )

        profile = service.profile(member)
        headshot = await profile.roblox.get_headshot()
        invoker = interaction.require_member()

        embed = roblox.build_embed(
            "Member Force-Linked",
            member,
            Color.brand_green(),
            rblx,
            resolved,
            headshot,
            previous_roblox_id=previous_roblox_id,
            enforcer=invoker,
        )
        logger.create_logged_task(roblox.send_log(self.bot, member.guild, embed), name=f"link-log-{member.id}")

        await interaction.success(
            f"{CommonEmojis.SUCCESS} **Linked {member.mention} to `{rblx.username}` (`{resolved}`).**"
        )


async def setup(bot: CircuitBot):
    await bot.add_cog(Force(bot))
