from discord.ext import tasks

from .ai import handle_ticket_message_event, handle_ticket_typing_event, run_sla_fallback_sweep
from .config import (
    BOT_CONFIG_SYNC_INTERVAL_SECONDS,
    get_autodelete_config,
    get_leaderboard_config,
    set_leaderboard_config,
)
from .helpers import (
    handle_autodelete_message,
    handle_dm_payment_message,
    handle_raw_autodelete_message_edit,
    handle_sticky_on_message,
    post_or_edit_leaderboard,
    sync_autodelete_automod_rule,
)
from .remote_sync import is_remote_sync_enabled, pull_remote_config, send_heartbeat
from .server_tag import (
    run_server_tag_role_sweep,
    schedule_member_tag_sync_on_activity,
    sync_member_server_tag_role,
)
from .tickets.manager import run_ticket_auto_close_sweep


def register_lifecycle(bot):
    @tasks.loop(minutes=5)
    async def leaderboard_scheduler():
        for guild in bot.guilds:
            await post_or_edit_leaderboard(bot, guild.id, get_leaderboard_config, set_leaderboard_config)

    @leaderboard_scheduler.before_loop
    async def before_scheduler():
        await bot.wait_until_ready()

    @tasks.loop(seconds=BOT_CONFIG_SYNC_INTERVAL_SECONDS)
    async def remote_config_sync_loop():
        await pull_remote_config(getattr(bot, "http_session", None))

    @remote_config_sync_loop.before_loop
    async def before_remote_config_sync():
        await bot.wait_until_ready()

    @tasks.loop(minutes=5)
    async def remote_heartbeat_loop():
        await send_heartbeat(bot)

    @remote_heartbeat_loop.before_loop
    async def before_remote_heartbeat():
        await bot.wait_until_ready()

    @tasks.loop(seconds=30)
    async def ticket_sla_fallback_loop():
        await run_sla_fallback_sweep(bot)

    @ticket_sla_fallback_loop.before_loop
    async def before_ticket_sla_fallback():
        await bot.wait_until_ready()

    @tasks.loop(seconds=60)
    async def ticket_auto_close_loop():
        await run_ticket_auto_close_sweep(bot)

    @ticket_auto_close_loop.before_loop
    async def before_ticket_auto_close():
        await bot.wait_until_ready()

    @tasks.loop(minutes=10)
    async def server_tag_sweep_loop():
        await run_server_tag_role_sweep(bot)

    @server_tag_sweep_loop.before_loop
    async def before_server_tag_sweep():
        await bot.wait_until_ready()

    @bot.event
    async def on_ready():
        print(f"✅ Bot aktif sebagai {bot.user} (ID: {bot.user.id})")
        print(f"   Terhubung ke {len(bot.guilds)} server")
        if not leaderboard_scheduler.is_running():
            leaderboard_scheduler.start()
            print("✅ Leaderboard scheduler dimulai")

        if is_remote_sync_enabled():
            await send_heartbeat(bot)
            if not remote_config_sync_loop.is_running():
                remote_config_sync_loop.start()
                print(f"✅ Remote config sync dimulai (interval {BOT_CONFIG_SYNC_INTERVAL_SECONDS}s)")
            if not remote_heartbeat_loop.is_running():
                remote_heartbeat_loop.start()
                print("✅ Remote heartbeat dimulai (interval 5m)")

        if not ticket_sla_fallback_loop.is_running():
            ticket_sla_fallback_loop.start()
            print("✅ Ticket AI SLA fallback watcher dimulai (interval 30s)")

        if not ticket_auto_close_loop.is_running():
            ticket_auto_close_loop.start()
            print("✅ Ticket auto-close & auto-rating dimulai (interval 60s)")

        if not server_tag_sweep_loop.is_running():
            server_tag_sweep_loop.start()
            print("✅ Server Tag ('Anak Medusa') auto-role sweep dimulai (interval 10m)")

        for guild in bot.guilds:
            cfg = get_autodelete_config(guild.id)
            if cfg.get("enabled"):
                ok, msg = await sync_autodelete_automod_rule(bot, guild)
                print(f"🛡️ Auto-Delete sync [{guild.name}]: {msg}")

    @bot.listen("on_guild_join")
    async def on_guild_join_sync(_guild):
        if is_remote_sync_enabled():
            await send_heartbeat(bot)

    @bot.listen("on_guild_remove")
    async def on_guild_remove_sync(_guild):
        if is_remote_sync_enabled():
            await send_heartbeat(bot)

    @bot.listen("on_message")
    async def on_message_autodelete(message):
        if message and message.guild is None:
            await handle_dm_payment_message(bot, message)
            return
        if message and message.guild and message.author and not message.author.bot:
            schedule_member_tag_sync_on_activity(bot, message.author, source="message")
        handled_ticket = await handle_ticket_message_event(bot, message)
        if handled_ticket:
            return
        deleted = await handle_autodelete_message(message)
        if not deleted:
            await handle_sticky_on_message(bot, message)

    @bot.listen("on_typing")
    async def on_typing_ticket_debounce(channel, user, _when):
        await handle_ticket_typing_event(bot, channel, user)

    @bot.listen("on_member_update")
    async def on_member_update_server_tag(before, after):
        if after and not after.bot and after.guild:
            before_pg = getattr(before, "primary_guild", None)
            after_pg = getattr(after, "primary_guild", None)
            if before_pg != after_pg:
                await sync_member_server_tag_role(bot, after, force_rest=False, source="member_update")

    @bot.listen("on_user_update")
    async def on_user_update_server_tag(before, after):
        if not after or after.bot:
            return
        before_pg = getattr(before, "primary_guild", None)
        after_pg = getattr(after, "primary_guild", None)
        if before_pg == after_pg:
            return
        for guild in bot.guilds:
            member = guild.get_member(after.id)
            if member:
                await sync_member_server_tag_role(bot, member, force_rest=False, source="user_update")

    @bot.listen("on_message_edit")
    async def on_message_edit_autodelete(_before, after):
        await handle_autodelete_message(after)

    @bot.listen("on_raw_message_edit")
    async def on_raw_message_edit_autodelete(payload):
        await handle_raw_autodelete_message_edit(bot, payload)

    return leaderboard_scheduler
