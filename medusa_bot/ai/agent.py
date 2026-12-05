import asyncio
import re
from typing import Optional

import discord

from ..config import get_ai_global_config, get_ticket_ai_config
from ..helpers import get_message_image_url
from ..tickets.debounce import ChannelMessageDebouncer
from ..tickets.manager import (
    escalate_ticket,
    handle_proof_upload,
    is_staff_member,
)
from ..tickets.store import get_ticket_store, now_ts
from .guardrails import (
    build_static_fallback_message,
    estimate_cost_usd,
    is_within_work_hours,
    should_ai_respond_now,
)
from .prompts import build_conversation_messages, build_system_prompt
from .provider import LLMClient, build_tool_result_turns
from .tools import TOOL_DEFINITIONS, execute_tool

MAX_TOOL_ITERATIONS = 3
RECENT_CONTEXT_LIMIT = 8
_EMPTY_CONTENT_HINT_SENT: set[int] = set()


def _strip_bot_mention(text: str, bot_user_id: Optional[int]) -> str:
    cleaned = (text or "").strip()
    if not cleaned or not bot_user_id:
        return cleaned
    cleaned = re.sub(rf"<@!?{int(bot_user_id)}>", "", cleaned).strip()
    return cleaned


def attach_ticket_ai_runtime(bot) -> ChannelMessageDebouncer:
    """
    Attaches the per-channel Message Coalescing Debouncer to the bot instance.
    """

    def _get_timing() -> tuple[float, float]:
        ai_cfg = get_ai_global_config()
        return (
            float(ai_cfg.get("debounce_seconds", 5)),
            float(ai_cfg.get("max_wait_seconds", 12)),
        )

    async def _on_flush(channel_id: int, combined_text: str, latest_message: Optional[discord.Message]):
        await process_debounced_customer_message(bot, channel_id, combined_text, latest_message)

    debouncer = ChannelMessageDebouncer(on_flush=_on_flush, get_timing=_get_timing)
    bot.ticket_debouncer = debouncer
    return debouncer


async def handle_ticket_message_event(bot, message: discord.Message) -> bool:
    """
    Intercepts messages inside medusa-bot ticket channels.
    Returns True if the message belonged to a ticket channel.
    """
    if not message or not message.guild or not message.author or message.author.bot:
        return False
    if not isinstance(message.channel, discord.TextChannel):
        return False

    store = get_ticket_store()
    ticket = await store.get_ticket(message.channel.id)
    if not ticket or ticket.get("status") == "CLOSED":
        return False

    content = _strip_bot_mention(message.content or "", getattr(bot.user, "id", None))
    is_ticket_owner = str(message.author.id) == str(ticket.get("user_id"))

    # 1. Auto Human Takeover: when a staff/admin (OTHER than the ticket creator) replies,
    # immediately pause AI & cancel debounce. Allowing the ticket creator to chat even if
    # they hold an admin role lets owners self-test tickets cleanly.
    if is_staff_member(message.author, message.guild) and not is_ticket_owner:
        debouncer = getattr(bot, "ticket_debouncer", None)
        if debouncer:
            debouncer.cancel_channel(message.channel.id)
        await store.update_ticket(
            message.channel.id,
            ai_paused=1,
            paused_by=str(message.author.id),
            last_admin_msg_at=now_ts(),
        )
        print(f"🛑 [AI CS] human_takeover ch={message.channel.id} admin={message.author}")
        if content:
            await store.append_message(
                message.channel.id,
                role="admin",
                content=content,
                author_name=str(message.author),
            )
        return True

    # 2. Customer message inside ticket
    if not is_ticket_owner:
        return True

    # Hard Guardrail: Payment proof image locks draft & notifies admin (AI never verifies transfers)
    image_url = get_message_image_url(message)
    if image_url and ticket.get("status") in ("AWAITING_PAYMENT", "QUOTED"):
        await handle_proof_upload(bot, message, ticket, image_url)
        return True

    if not content:
        if not message.attachments and not message.embeds:
            print(
                f"⚠️ [AI CS] empty_content ch={message.channel.id} user={message.author} "
                "(Message Content Intent OFF — arahkan customer pakai tombol Chat AI / Reply pesan bot)"
            )
            if message.channel.id not in _EMPTY_CONTENT_HINT_SENT:
                _EMPTY_CONTENT_HINT_SENT.add(message.channel.id)
                if len(_EMPTY_CONTENT_HINT_SENT) > 500:
                    _EMPTY_CONTENT_HINT_SENT.clear()
                bot_mention = bot.user.mention if getattr(bot, "user", None) else "@MedusaBot"
                await message.channel.send(
                    f"💡 Kak {message.author.mention}, supaya asisten AI bisa membaca pesanmu, "
                    f"klik tombol **💬 Tanya / Chat AI** di atas atau **Reply** pesan bot ini / tag {bot_mention} ya! "
                    "Untuk langsung buat order & QRIS, klik **✅ Konfirmasi & Buat Order**."
                )
        return True

    await store.append_message(
        message.channel.id,
        role="user",
        content=content,
        author_name=str(message.author),
    )
    ticket = await store.update_ticket(
        message.channel.id,
        last_customer_msg_at=now_ts(),
    ) or ticket

    daily_usage = await store.get_daily_usage()
    allowed, reason = should_ai_respond_now(message.guild.id, ticket, daily_usage)

    if not allowed:
        print(f"ℹ️ [AI CS] skip ch={message.channel.id} user={message.author} reason={reason}")
        if reason == "TURN_LIMIT_EXCEEDED":
            await escalate_ticket(
                bot,
                message.channel,
                reason="Batas percakapan AI per ticket tercapai (diteruskan ke admin)",
                notify_customer=True,
            )
        elif reason == "BUDGET_EXCEEDED":
            ticket_cfg = get_ticket_ai_config(message.guild.id)
            await store.update_ticket(message.channel.id, ai_paused=1, paused_by="BUDGET_CAP")
            await message.channel.send(build_static_fallback_message(reason, ticket_cfg))
        return True

    print(f"⏳ [AI CS] enqueue ch={message.channel.id} user={message.author} trigger={reason}")
    debouncer: Optional[ChannelMessageDebouncer] = getattr(bot, "ticket_debouncer", None)
    if debouncer is not None:
        debouncer.enqueue(message.channel.id, content, context=message)
    else:
        await process_debounced_customer_message(bot, message.channel.id, content, message)
    return True


async def handle_direct_modal_ai_chat(
    bot,
    channel: discord.TextChannel,
    author: discord.abc.User,
    text: str,
) -> tuple[bool, str]:
    """
    Entry point for the '💬 Tanya / Chat AI' Modal button (works 100% WITHOUT Message Content Intent).
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return False, "Pesan tidak boleh kosong."

    store = get_ticket_store()
    ticket = await store.get_ticket(channel.id)
    if not ticket or ticket.get("status") == "CLOSED":
        return False, "Channel ini bukan ticket aktif."

    await channel.send(f"💬 **{author.display_name}:** {cleaned[:1800]}")
    await store.append_message(channel.id, role="user", content=cleaned, author_name=str(author))
    ticket = await store.update_ticket(channel.id, last_customer_msg_at=now_ts()) or ticket

    daily_usage = await store.get_daily_usage()
    allowed, reason = should_ai_respond_now(channel.guild.id, ticket, daily_usage)
    if not allowed:
        print(f"ℹ️ [AI CS] modal_skip ch={channel.id} user={author} reason={reason}")
        if reason == "TURN_LIMIT_EXCEEDED":
            await escalate_ticket(
                bot,
                channel,
                reason="Batas percakapan AI per ticket tercapai (diteruskan ke admin)",
                notify_customer=True,
            )
            return True, "Pesan dicatat & diteruskan ke admin."
        if reason == "BUDGET_EXCEEDED":
            ticket_cfg = get_ticket_ai_config(channel.guild.id)
            await store.update_ticket(channel.id, ai_paused=1, paused_by="BUDGET_CAP")
            await channel.send(build_static_fallback_message(reason, ticket_cfg))
            return True, "Pesan dicatat (budget AI harian tercapai, diteruskan ke admin)."
        if reason in ("INSIDE_WORK_HOURS", "WAITING_ADMIN_SLA", "MODE_OFF"):
            return True, "Pesan terkirim ke ticket! Admin akan segera membalas (atau AI masuk otomatis jika admin belum membalas)."
        if reason == "AI_PAUSED_HUMAN_TAKEOVER":
            return True, "Pesan terkirim! Ticket ini sedang ditangani langsung oleh admin."
        return True, f"Pesan terkirim ke ticket (status AI: `{reason}`)."

    print(f"🚀 [AI CS] modal_direct ch={channel.id} user={author} trigger={reason}")
    asyncio.create_task(process_debounced_customer_message(bot, channel.id, cleaned, None))
    return True, "Pesan terkirim — AI CS sedang memproses jawabanmu..."


async def process_debounced_customer_message(
    bot,
    channel_id: int,
    combined_text: str,
    latest_message: Optional[discord.Message] = None,
) -> None:
    store = get_ticket_store()
    ticket = await store.get_ticket(channel_id)
    if not ticket:
        return

    guild = bot.get_guild(int(ticket["guild_id"]))
    channel = (latest_message.channel if latest_message else None) or (
        guild.get_channel(channel_id) if guild else None
    )
    if not isinstance(channel, discord.TextChannel) or not guild:
        return

    # Re-check guardrails right before LLM call (e.g. admin may have replied during debounce window)
    daily_usage = await store.get_daily_usage()
    allowed, reason = should_ai_respond_now(guild.id, ticket, daily_usage)
    if not allowed:
        return

    session = getattr(bot, "http_session", None)
    if session is None or session.closed:
        return

    ai_cfg = get_ai_global_config()
    provider = str(ai_cfg.get("provider") or "gemini").lower()
    model_name = str(ai_cfg.get("model_name") or "gemini-3.5-flash-lite")

    draft = await store.get_draft(channel_id)
    recent_messages = await store.get_recent_messages(channel_id, limit=RECENT_CONTEXT_LIMIT)
    if not recent_messages and combined_text:
        recent_messages = [{"role": "user", "content": combined_text}]

    system_prompt = build_system_prompt(guild.id, ticket, draft)
    conv_messages = build_conversation_messages(recent_messages, rolling_summary=ticket.get("rolling_summary"))

    llm = LLMClient(session)
    extra_turns: list[dict] = []
    total_prompt_tokens = 0
    total_completion_tokens = 0
    final_reply_text = ""

    try:
        async with channel.typing():
            for _step in range(MAX_TOOL_ITERATIONS):
                resp = await llm.generate(
                    system_prompt=system_prompt,
                    messages=conv_messages,
                    tool_defs=TOOL_DEFINITIONS,
                    extra_turns=extra_turns,
                )
                total_prompt_tokens += resp.prompt_tokens
                total_completion_tokens += resp.completion_tokens

                if not resp.tool_calls:
                    final_reply_text = resp.text
                    break

                tool_results = []
                for call in resp.tool_calls:
                    res = await execute_tool(
                        name=call.name,
                        arguments=call.arguments,
                        bot=bot,
                        channel=channel,
                        ticket=ticket,
                    )
                    print(f"🛠️ [AI CS] tool ch={channel_id} name={call.name} ok={res.get('ok')}")
                    tool_results.append((call, res))

                extra_turns.extend(build_tool_result_turns(provider, resp.raw_turn, tool_results))

                # Refresh system prompt with updated deterministic draft state for the next turn
                ticket = await store.get_ticket(channel_id) or ticket
                draft = await store.get_draft(channel_id)
                system_prompt = build_system_prompt(guild.id, ticket, draft)

                if resp.text:
                    final_reply_text = resp.text
    except Exception as e:
        print(f"⚠️ [AI CS Agent] Error ch={channel_id}: {e}")
        ticket_cfg = get_ticket_ai_config(guild.id)
        await channel.send(build_static_fallback_message("API_ERROR", ticket_cfg))
        return

    est_cost = estimate_cost_usd(model_name, total_prompt_tokens, total_completion_tokens)
    await store.record_ai_usage(channel_id, total_prompt_tokens, total_completion_tokens, est_cost)
    print(
        f"🤖 [AI CS] replied ch={channel_id} provider={provider} model={model_name} "
        f"in={total_prompt_tokens} out={total_completion_tokens} cost=${est_cost:.5f}"
    )

    # Final safety check: if admin replied while LLM was thinking, drop AI message to avoid collision
    fresh_ticket = await store.get_ticket(channel_id)
    if fresh_ticket and int(fresh_ticket.get("ai_paused") or 0) == 1 and fresh_ticket.get("paused_by"):
        return

    reply_clean = (final_reply_text or "").strip()
    if reply_clean:
        await channel.send(reply_clean[:1950])
        await store.append_message(channel_id, role="assistant", content=reply_clean, author_name="MedusaBlox AI CS")


async def run_sla_fallback_sweep(bot) -> None:
    """
    Runs periodically (every 30s) for guilds in ON_DUTY_FALLBACK mode:
    If a customer opened/messaged a ticket during working hours and no admin replied
    within `fallback_delay_seconds`, AI automatically steps in to help.
    """
    store = get_ticket_store()
    pending = await store.list_open_tickets_waiting_fallback()
    if not pending:
        return

    now = now_ts()
    for ticket in pending:
        try:
            guild_id = int(ticket["guild_id"])
            channel_id = int(ticket["channel_id"])
            ticket_cfg = get_ticket_ai_config(guild_id)
            if not ticket_cfg.get("enabled"):
                continue
            if str(ticket_cfg.get("mode") or "").upper() != "ON_DUTY_FALLBACK":
                continue
            if not is_within_work_hours(ticket_cfg):
                continue

            delay = int(ticket_cfg.get("fallback_delay_seconds") or 240)
            last_cust = int(ticket.get("last_customer_msg_at") or 0)
            if last_cust <= 0 or (now - last_cust) < delay:
                continue

            # Mark triggered first to prevent duplicate sweeps
            await store.update_ticket(channel_id, fallback_triggered=1)
            recent = await store.get_recent_messages(channel_id, limit=5)
            combined = "\n".join(m["content"] for m in recent if m.get("role") == "user")
            if not combined:
                combined = "Customer membuka ticket dan belum mendapat balasan admin."
            asyncio.create_task(process_debounced_customer_message(bot, channel_id, combined, None))
        except Exception as e:
            print(f"⚠️ [SLA Fallback Sweep] Error: {e}")
