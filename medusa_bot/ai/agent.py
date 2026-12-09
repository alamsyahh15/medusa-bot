import asyncio
import re
from typing import Optional

import discord

from ..config import get_ai_global_config, get_ticket_ai_config
from ..helpers import extract_gamepass_id, get_message_image_url
from ..tickets.debounce import ChannelMessageDebouncer
from ..tickets.manager import (
    confirm_and_create_ticket_order,
    escalate_ticket,
    get_missing_draft_slots,
    is_staff_member,
    maybe_prompt_chat_image_as_proof,
)
from ..tickets.store import get_ticket_store, now_ts
from .guardrails import (
    build_static_fallback_message,
    estimate_cost_usd,
    is_within_work_hours,
    should_ai_respond_now,
)
from .prompts import build_conversation_messages, build_static_system_prompt, build_ticket_state_block
from .provider import LLMClient, build_tool_result_turns
from .tools import execute_tool, get_tool_definitions

MAX_TOOL_ITERATIONS = 3
RECENT_CONTEXT_LIMIT = 5

_FAST_CONFIRM_WORDS = {
    "ya",
    "iya",
    "iyaa",
    "yap",
    "yep",
    "yes",
    "ok",
    "oke",
    "okee",
    "okey",
    "okay",
    "gas",
    "gass",
    "gaskeun",
    "lanjut",
    "benar",
    "bener",
    "cocok",
    "sesuai",
    "buat",
    "buatkan",
    "bikinin",
    "konfirmasi",
    "confirm",
    "qris",
    "bayar",
    "siap",
    "boleh",
    "deal",
    "setuju",
    "acc",
}
_FAST_FILLER_WORDS = {"kak", "ka", "min", "admin", "bang", "bro", "sis", "ya", "deh", "dong", "aja", "yuk", "langsung"}


def _is_pure_confirm_text(text: str) -> bool:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower()).strip()
    if not cleaned:
        return False
    tokens = [t for t in cleaned.split() if t]
    if not tokens or len(tokens) > 4:
        return False
    has_confirm = any(t in _FAST_CONFIRM_WORDS for t in tokens)
    all_allowed = all((t in _FAST_CONFIRM_WORDS or t in _FAST_FILLER_WORDS) for t in tokens)
    return has_confirm and all_allowed


async def _try_deterministic_fast_path(
    bot,
    channel: discord.TextChannel,
    guild: discord.Guild,
    ticket: dict,
    draft: Optional[dict],
    combined_text: str,
) -> Optional[str]:
    """
    Zero-LLM fast path for purely deterministic order actions (saves 100% LLM input+output tokens):
    1) Short explicit confirmation when draft is complete & eligible -> immediately creates order + QRIS.
    2) Pure Gamepass URL/ID message when awaiting Gamepass -> immediately saves gamepass_id.
    Returns reply text if handled, otherwise None to fall through to LLM.
    """
    if str(ticket.get("ticket_type") or "order").lower() != "order" or not draft:
        return None
    if int(draft.get("is_locked") or 0) == 1 or str(draft.get("qris_status") or "") == "ACTIVE":
        return None

    text_clean = (combined_text or "").strip()
    if not text_clean:
        return None

    missing = get_missing_draft_slots(draft)

    # Fast path 1: Pure Gamepass link/ID submission when method='gamepass' and gamepass_id missing
    if draft.get("method") == "gamepass" and not draft.get("gamepass_id"):
        if len(text_clean.split()) <= 3 and "?" not in text_clean:
            gp_id = extract_gamepass_id(text_clean)
            if gp_id:
                res = await execute_tool(
                    name="update_order_draft",
                    arguments={"gamepass_input": text_clean},
                    bot=bot,
                    channel=channel,
                    ticket=ticket,
                )
                if res.get("ok"):
                    d = res.get("draft") or {}
                    total_fmt = d.get("total_formatted") or ""
                    total_part = f" (Total **{total_fmt}**)" if total_fmt else ""
                    if not (res.get("missing_slots") or []):
                        return f"Sip kak, Gamepass ID `{gp_id}` udah kesimpan{total_part}! Langsung gas buat order & QRIS?"
                    return f"Sip kak, Gamepass ID `{gp_id}` udah kesimpan! Tinggal lengkapi data yang kurang ya."

    # Fast path 2: Pure confirmation when draft is complete and eligible
    not_elig_group = draft.get("method") == "group" and draft.get("eligibility_status") == "NOT_ELIGIBLE"
    if not missing and not not_elig_group and _is_pure_confirm_text(text_clean):
        res = await confirm_and_create_ticket_order(bot, channel, guild)
        if res.get("ok"):
            order_no = res.get("order_number") or ""
            order_label = f" **{order_no}**" if order_no else ""
            after_hours_note = (
                " Admin sedang di luar jam online, jadi pesanan langsung diproses begitu admin online ya."
                if not is_within_work_hours(get_ticket_ai_config(guild.id))
                else ""
            )
            warning_note = f" ({res['order_warning']})" if res.get("order_warning") else ""
            if res.get("awaiting_payment_method"):
                return (
                    f"Sip kak, order{order_label} udah siap! "
                    f"Pilih **🇮🇩 QRIS Indonesia** atau **🌐 QRIS Luar Negeri** (atau **🏦 Transfer Bank** jika ≥ Rp 1.000.000) di tombol atas ya kak.{after_hours_note}{warning_note}"
                )
            return (
                f"Sip kak, order{order_label} & instruksi pembayaran udah dibuat di atas ya! "
                f"Langsung bayar dan kirim bukti transfer di sini.{after_hours_note}{warning_note}"
            )

    return None


def _strip_bot_mention(text: str, bot_user_id: Optional[int]) -> str:
    cleaned = (text or "").strip()
    if not cleaned or not bot_user_id:
        return cleaned
    return re.sub(rf"<@!?{int(bot_user_id)}>", "", cleaned).strip()


def attach_ticket_ai_runtime(bot) -> ChannelMessageDebouncer:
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
    Intercepts natural chat messages inside medusa-bot ticket channels (Message Content Intent ON).
    Returns True if message belonged to a ticket channel.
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

    # 1. Auto Human Takeover: when admin/support (OTHER than the ticket creator) replies, pause AI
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

    # Safeguard: never blindly treat random chat images as payment proof;
    # prompt confirmation button when status == AWAITING_PAYMENT & payment instruction is active.
    image_url = get_message_image_url(message)
    if image_url:
        prompted = await maybe_prompt_chat_image_as_proof(message, ticket)
        if prompted and not content:
            await store.append_message(
                message.channel.id,
                role="user",
                content="[Lampiran Gambar]",
                author_name=str(message.author),
            )
            return True

    if not content:
        if not message.attachments and not message.embeds:
            mc_enabled = getattr(getattr(bot, "intents", None), "message_content", False)
            print(
                f"⚠️ [AI CS] empty_content ch={message.channel.id} user={message.author} "
                f"intent_message_content={mc_enabled} "
                "(pastikan ENABLE_MESSAGE_CONTENT_INTENT=1 & ENABLE_MEMBERS_INTENT=0 di qris-bot.service)"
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


async def trigger_ai_reply_for_support_opening(
    bot,
    channel: discord.TextChannel,
    initial_question: str,
) -> None:
    """
    Immediately runs AI CS on a newly opened Support / Limited Item ticket if guardrails allow,
    so customers asking about Limited Item stock get an instant live answer.
    """
    store = get_ticket_store()
    ticket = await store.get_ticket(channel.id)
    if not ticket:
        return
    daily_usage = await store.get_daily_usage()
    allowed, reason = should_ai_respond_now(channel.guild.id, ticket, daily_usage)
    if not allowed:
        print(f"ℹ️ [AI CS] support_open_skip ch={channel.id} reason={reason}")
        return
    print(f"🚀 [AI CS] support_open ch={channel.id} trigger={reason}")
    asyncio.create_task(process_debounced_customer_message(bot, channel.id, initial_question, None))


async def process_debounced_customer_message(
    bot,
    channel_id: int,
    combined_text: str,
    latest_message: Optional[discord.Message] = None,
    mention_customer: bool = False,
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

    daily_usage = await store.get_daily_usage()
    allowed, _reason = should_ai_respond_now(guild.id, ticket, daily_usage)
    if not allowed:
        return

    session = getattr(bot, "http_session", None)
    if session is None or session.closed:
        return

    ai_cfg = get_ai_global_config()
    provider = str(ai_cfg.get("provider") or "gemini").lower()
    model_name = str(ai_cfg.get("model_name") or "gemini-3.5-flash-lite")

    draft = await store.get_draft(channel_id)

    # Zero-LLM Fast Path: handle pure confirmations / Gamepass links deterministically (0 tokens)
    customer_id = ticket.get("user_id")
    mention_prefix = f"<@{customer_id}> " if (mention_customer and customer_id) else ""

    fast_reply = await _try_deterministic_fast_path(bot, channel, guild, ticket, draft, combined_text)
    if fast_reply:
        print(f"⚡ [AI CS] fast_path_0_tokens ch={channel_id}")
        await store.update_ticket(channel_id, last_ai_msg_at=now_ts())
        out_fast = (
            f"{mention_prefix}{fast_reply}"
            if (mention_prefix and f"<@{customer_id}>" not in fast_reply)
            else fast_reply
        )
        await channel.send(out_fast[:1950])
        await store.append_message(channel_id, role="assistant", content=out_fast, author_name="MedusaBlox AI CS")
        return

    recent_messages = await store.get_recent_messages(channel_id, limit=RECENT_CONTEXT_LIMIT)
    if not recent_messages and combined_text:
        recent_messages = [{"role": "user", "content": combined_text}]

    # Keep system_prompt & tool_defs 100% static across turns/tickets for maximum prompt cache hits
    system_prompt = build_static_system_prompt(guild.id)
    tool_defs = get_tool_definitions(str(ticket.get("ticket_type") or "order"))
    state_block = build_ticket_state_block(guild.id, ticket, draft)
    conv_messages = build_conversation_messages(
        recent_messages,
        rolling_summary=ticket.get("rolling_summary"),
        current_user_text=combined_text,
        state_block=state_block,
    )

    llm = LLMClient(session)
    extra_turns: list[dict] = []
    total_prompt_tokens = 0
    total_cached_tokens = 0
    total_completion_tokens = 0
    final_reply_text = ""

    try:
        async with channel.typing():
            for _step in range(MAX_TOOL_ITERATIONS):
                resp = await llm.generate(
                    system_prompt=system_prompt,
                    messages=conv_messages,
                    tool_defs=tool_defs,
                    extra_turns=extra_turns,
                )
                total_prompt_tokens += resp.prompt_tokens
                total_cached_tokens += resp.cached_tokens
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

                # Refresh local ticket snapshot without mutating system_prompt (preserves prompt cache!)
                ticket = await store.get_ticket(channel_id) or ticket

                if resp.text:
                    final_reply_text = resp.text
    except Exception as e:
        print(f"⚠️ [AI CS Agent] Error ch={channel_id}: {e}")
        ticket_cfg = get_ticket_ai_config(guild.id)
        fallback_err_msg = build_static_fallback_message("API_ERROR", ticket_cfg)
        if mention_prefix:
            fallback_err_msg = f"{mention_prefix}{fallback_err_msg}"
        await channel.send(fallback_err_msg)
        return

    est_cost = estimate_cost_usd(
        model_name,
        total_prompt_tokens,
        total_completion_tokens,
        cached_tokens=total_cached_tokens,
    )
    await store.record_ai_usage(
        channel_id,
        total_prompt_tokens,
        total_completion_tokens,
        est_cost,
        cached_tokens=total_cached_tokens,
        ai_model=model_name,
    )
    print(
        f"🤖 [AI CS] replied ch={channel_id} provider={provider} model={model_name} "
        f"in={total_prompt_tokens} cached={total_cached_tokens} out={total_completion_tokens} cost=${est_cost:.5f}"
    )

    fresh_ticket = await store.get_ticket(channel_id)
    if fresh_ticket and int(fresh_ticket.get("ai_paused") or 0) == 1 and fresh_ticket.get("paused_by"):
        return

    reply_clean = (final_reply_text or "").strip()
    if reply_clean:
        if mention_prefix and f"<@{customer_id}>" not in reply_clean:
            reply_clean = f"{mention_prefix}{reply_clean}"
        await channel.send(reply_clean[:1950])
        await store.append_message(channel_id, role="assistant", content=reply_clean, author_name="MedusaBlox AI CS")


async def handle_ticket_typing_event(bot, channel, user) -> None:
    """
    When the ticket customer is actively typing while a debounce timer is running,
    extend the debounce window slightly so multi-bubble messages stay grouped into 1 AI call.
    """
    if not channel or not user or getattr(user, "bot", False):
        return
    if not isinstance(channel, discord.TextChannel):
        return
    debouncer: Optional[ChannelMessageDebouncer] = getattr(bot, "ticket_debouncer", None)
    if debouncer is None:
        return
    store = get_ticket_store()
    ticket = await store.get_ticket(channel.id)
    if not ticket or str(user.id) != str(ticket.get("user_id")):
        return
    debouncer.extend_on_typing(channel.id, extra_seconds=4.0)


async def run_sla_fallback_sweep(bot) -> None:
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

            await store.update_ticket(channel_id, fallback_triggered=1)
            recent = await store.get_recent_messages(channel_id, limit=5)
            combined = "\n".join(m["content"] for m in recent if m.get("role") == "user")
            if not combined:
                combined = "Customer membuka ticket dan belum mendapat balasan admin."
            asyncio.create_task(
                process_debounced_customer_message(
                    bot,
                    channel_id,
                    combined,
                    None,
                    mention_customer=True,
                )
            )
        except Exception as e:
            print(f"⚠️ [SLA Fallback Sweep] Error: {e}")
