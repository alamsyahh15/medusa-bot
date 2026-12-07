import aiohttp
import discord
from discord.ext import commands

from .config import (
    DISCORD_TOKEN,
    ENABLE_MEMBERS_INTENT,
    ENABLE_MESSAGE_CONTENT_INTENT,
    HTTP_TIMEOUT_SECONDS,
    set_bot_meta_value,
    should_sync_slash_commands,
)
from .ai import attach_ticket_ai_runtime
from .lifecycle import register_lifecycle
from .rating import RatingRequestView
from .remote_sync import (
    attach_remote_sync,
    bootstrap_local_config_to_remote,
    is_remote_sync_enabled,
    pull_remote_config,
)
from .stock import StockNotifView
from .slash_commands import register_slash_commands
from .tickets.store import get_ticket_store
from .tickets.views import (
    SupportTicketControlView,
    TicketBankPaymentActionView,
    TicketControlView,
    TicketEligibilityFallbackView,
    TicketPanelView,
    TicketPaymentMethodChoiceView,
    TicketProofAdminView,
    TicketQrisActionView,
    TicketQrisWithBankActionView,
    TicketRevisionActionView,
)


intents = discord.Intents.default()
intents.message_content = ENABLE_MESSAGE_CONTENT_INTENT
intents.members = ENABLE_MEMBERS_INTENT


class QRISBot(commands.Bot):
    def __init__(self, custom_intents: discord.Intents = None):
        super().__init__(command_prefix="!", intents=custom_intents or intents)
        self.http_session: aiohttp.ClientSession = None

    async def setup_hook(self):
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
        self.http_session = aiohttp.ClientSession(timeout=timeout)
        await get_ticket_store().init_db()
        attach_ticket_ai_runtime(self)
        attach_remote_sync(self)
        if is_remote_sync_enabled():
            await bootstrap_local_config_to_remote(self.http_session)
            await pull_remote_config(self.http_session, force=True)
        self.add_view(RatingRequestView())
        self.add_view(StockNotifView())
        self.add_view(TicketPanelView())
        self.add_view(TicketControlView())
        self.add_view(TicketEligibilityFallbackView())
        self.add_view(SupportTicketControlView())
        self.add_view(TicketRevisionActionView())
        self.add_view(TicketPaymentMethodChoiceView())
        self.add_view(TicketQrisActionView())
        self.add_view(TicketQrisWithBankActionView())
        self.add_view(TicketBankPaymentActionView())
        self.add_view(TicketProofAdminView())
        should_sync, remaining_seconds = should_sync_slash_commands()
        if not should_sync:
            print(f"⏭️ Slash command sync dilewati untuk hindari rate limit. Coba lagi dalam {remaining_seconds} detik.")
            return

        try:
            synced = await self.tree.sync()
            from datetime import datetime, timezone

            set_bot_meta_value("last_slash_sync_at", int(datetime.now(timezone.utc).timestamp()))
            print(f"✅ Slash commands synced: {len(synced)} commands")
        except Exception as e:
            print(f"❌ Sync error: {e}")

    async def close(self):
        if self.http_session:
            await self.http_session.close()
        await super().close()


def create_bot(custom_intents: discord.Intents = None) -> QRISBot:
    bot = QRISBot(custom_intents=custom_intents)
    register_slash_commands(bot)
    register_lifecycle(bot)
    return bot


def run_bot():
    if not DISCORD_TOKEN:
        print("❌ DISCORD_TOKEN belum diset!")
        return

    bot = create_bot()
    try:
        bot.run(DISCORD_TOKEN)
    except discord.PrivilegedIntentsRequired:
        if ENABLE_MESSAGE_CONTENT_INTENT and ENABLE_MEMBERS_INTENT:
            print(
                "⚠️ Server Members Intent belum aktif — mencoba ulang dengan "
                "message_content=True, members=False..."
            )
            mc_only_intents = discord.Intents.default()
            mc_only_intents.message_content = True
            mc_only_intents.members = False
            try:
                create_bot(custom_intents=mc_only_intents).run(DISCORD_TOKEN)
                return
            except discord.PrivilegedIntentsRequired:
                pass

        print(
            "⚠️ Privileged Intent (Message Content / Server Members) belum diaktifkan di Discord Developer Portal! "
            "Menjalankan ulang dengan fallback intent..."
        )
        fallback_intents = discord.Intents.default()
        fallback_intents.message_content = False
        fallback_intents.members = False
        fallback_bot = create_bot(custom_intents=fallback_intents)
        fallback_bot.run(DISCORD_TOKEN)
