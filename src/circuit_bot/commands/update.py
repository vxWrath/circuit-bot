from datetime import timedelta

import discord
from discord.ext import commands

from ..core import (
    CircuitBot,
    CircuitGroup,
    Color,
    CommonEmojis,
    DeferOptions,
    Interaction,
    InteractionOptions,
    cooldown,
    create_logged_task,
    shared_cooldown,
)
from ..modules import PlayerService, roblox


class Update(commands.Cog):
    def __init__(self, bot: CircuitBot):
        self.bot = bot

    update = CircuitGroup(name="update", description="Update your own data.", guild_only=True)

    @update.command(
        name="roblox",
        description="Update your linked Roblox account.",
        extras={"options": InteractionOptions(defer=DeferOptions(defer=True, ephemeral=True))},
    )
    @shared_cooldown("bloxlink", limit=1, duration=timedelta(minutes=1))
    @shared_cooldown("roblox", limit=1, duration=timedelta(minutes=1))
    @cooldown("weekly", limit=1, duration=timedelta(days=7))
    async def update_roblox(self, interaction: Interaction):
        member = interaction.require_member()
        service = self.bot.get_service(PlayerService)
        cooldowns = interaction.cooldowns

        # Resolve the account through Bloxlink, which also spends its quota.
        roblox_id = await self.bot.bloxlink.resolve_roblox_id(member.guild.id, member.id)
        await cooldowns.bloxlink.spend()

        if roblox_id is None:
            return await interaction.failure(f"{CommonEmojis.FAIL} **You aren't verified through Bloxlink.**")

        # The embed needs the profile anyway, and refusing a deleted account
        # before the write beats linking one.
        rblx = await service.roblox_user(roblox_id=roblox_id)
        await cooldowns.roblox.spend()

        if rblx is None:
            return await interaction.failure(f"{CommonEmojis.FAIL} **No Roblox user exists with id `{roblox_id}`.**")

        # Refuse when another player owns the account.  The reply names nobody -
        # who owns an account isn't something a user should learn here.
        existing = await service.profile_from_roblox_id(roblox_id)

        if existing is not None and existing.snowflake != member.id:
            return await interaction.failure(
                f"{CommonEmojis.FAIL} **That Roblox account is already linked to another Discord account.**"
            )

        profile = service.profile(member)
        player = await profile.ensure_player()
        previous_roblox_id = player.roblox_id

        # The spend reserves the weekly slot before the write, so a cache
        # failure can't fail the command after the link has already landed.
        await cooldowns.weekly.spend(limit=1, duration=timedelta(days=7))

        await profile.link_roblox(roblox_id)

        # The rename is part of the link: a Discord failure rolls the link
        # back, so the member never keeps a link they didn't see applied.
        try:
            await profile.set_nickname_from_roblox()
        except discord.HTTPException as e:
            # The update didn't land, so give the attempts back and undo the
            # link; the member can retry without waiting out a cooldown.
            await cooldowns.weekly.refund()
            await cooldowns.roblox.refund()
            await cooldowns.bloxlink.refund()

            if previous_roblox_id is None:
                await profile.unlink_roblox()
            else:
                await profile.link_roblox(previous_roblox_id)

            return await interaction.failure(
                f"{CommonEmojis.FAIL} **I couldn't update your nickname, so I reverted the link.** ({e})"
            )

        headshot = await profile.roblox.get_headshot()

        embed = roblox.build_embed(
            "Member Self-Linked",
            member,
            Color.brand_green(),
            rblx,
            roblox_id,
            headshot,
            previous_roblox_id=previous_roblox_id,
        )
        create_logged_task(roblox.send_log(self.bot, member.guild, embed), name=f"link-log-{member.id}")

        await interaction.success(
            f"{CommonEmojis.SUCCESS} **Successfully updated your linked roblox account to `{rblx.username}` (`{roblox_id}`).**"
        )


async def setup(bot: CircuitBot):
    await bot.add_cog(Update(bot))
