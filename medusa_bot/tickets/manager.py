import asyncio
import io
import math
import re
from datetime import datetime, timezone
from typing import Optional

import discord

from ..config import (
    CALC_RATES,
    CALC_TYPE_LABELS,
    get_admin_fee_rate,
    get_calc_min_robux,
    get_calc_rates,
    get_guild_config,
    get_order_role_ids,
    get_ticket_ai_config,
)
from ..helpers import (
    build_dynamic_qris_payload,
    calculate_qris_admin_fee,
    calculate_qris_total_with_admin_fee,
    format_datetime_gmt7,
    format_rupiah,
    generate_qris_image,
    get_order_roles,
    place_external_order,
    sanitize_roblox_username,
)
from ..remote_sync import push_ticket_summary
from ..stock import format_robux_amount, load_stock_info
from .store import get_ticket_store, now_ts

METHOD_ALIASES = {
    "group": "group",
    "instant": "group",
    "instant group": "group",
    "group payout": "group",
    "group_payout": "group",
    "group_fund": "group",
    "gp": "gamepass",
    "gamepass": "gamepass",
    "game pass": "gamepass",
    "gig": "gig",
    "gift": "gig",
    "gift in game": "gig",
    "send": "send",
    "via username": "send",
    "via_username": "send",
    "username": "send",
}

METHOD_TO_STOCK_KEY = {
    "group": "group_payout",
    "gamepass": "gamepass",
    "send": "via_username",
}


def normalize_order_method(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = re.sub(r"\s+", " ", str(raw).strip().lower())
    return METHOD_ALIASES.get(cleaned)


def compute_deterministic_quote(method: str, robux_amount: int) -> dict:
    """
    Single Source of Truth for deterministic Robux -> IDR + QRIS admin fee pricing.
    AI NEVER calculates prices on its own; all pricing flows through this function.
    """
    rates = get_calc_rates()
    min_robux = get_calc_min_robux()
    if robux_amount < min_robux:
        return {
            "ok": False,
            "error": "BELOW_MINIMUM",
            "message": f"Minimal order adalah {format_robux_amount(min_robux)} Robux.",
            "min_robux": min_robux,
        }

    unit_rate_per_1k = int(rates.get(method, CALC_RATES.get(method, 0)))
    if unit_rate_per_1k <= 0:
        return {
            "ok": False,
            "error": "INVALID_METHOD",
            "message": "Metode order tidak dikenali. Pilih: Instant Group, Gamepass, GIG, atau Send.",
        }

    subtotal_idr = int(math.ceil(robux_amount * unit_rate_per_1k / 1000))
    admin_fee_idr = int(calculate_qris_admin_fee(subtotal_idr))
    total_idr = int(calculate_qris_total_with_admin_fee(subtotal_idr))

    stock = load_stock_info()
    stock_key = METHOD_TO_STOCK_KEY.get(method)
    available_stock = int(stock.get(stock_key, 0)) if stock_key else None
    stock_warning = None
    if available_stock is not None and available_stock > 0 and robux_amount > available_stock:
        stock_warning = (
            f"Stok tercatat untuk {CALC_TYPE_LABELS.get(method, method)} saat ini "
            f"{format_robux_amount(available_stock)} Robux (kurang dari {format_robux_amount(robux_amount)} Robux)."
        )
    elif available_stock is not None and available_stock == 0:
        stock_warning = f"Stok tercatat untuk {CALC_TYPE_LABELS.get(method, method)} saat ini 0 (perlu konfirmasi admin)."

    return {
        "ok": True,
        "method": method,
        "method_label": CALC_TYPE_LABELS.get(method, method),
        "robux_amount": int(robux_amount),
        "unit_rate": unit_rate_per_1k,
        "admin_fee_rate": get_admin_fee_rate(),
        "subtotal_idr": subtotal_idr,
        "admin_fee_idr": admin_fee_idr,
        "total_idr": total_idr,
        "available_stock": available_stock,
        "stock_warning": stock_warning,
    }


def get_missing_draft_slots(draft: Optional[dict]) -> list[str]:
    draft = draft or {}
    missing = []
    if not draft.get("robux_amount"):
        missing.append("robux_amount")
    if not draft.get("method"):
        missing.append("method")
    if not draft.get("roblox_username"):
        missing.append("roblox_username")
    return missing


def is_staff_member(member: discord.abc.User, guild: Optional[discord.Guild]) -> bool:
    if not guild or not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator or member.guild_permissions.manage_channels:
        return True
    role_ids = set(get_order_role_ids(guild.id))
    return any(r.id in role_ids for r in member.roles)


def build_draft_summary_embed(
    ticket: dict,
    draft: Optional[dict],
    title: str = "📋 Ringkasan Draft Order",
    color: int = 0x2ECC71,
    extra_note: Optional[str] = None,
) -> discord.Embed:
    draft = draft or {}
    embed = discord.Embed(title=title, color=color, timestamp=datetime.now(timezone.utc))
    method = draft.get("method")
    method_label = CALC_TYPE_LABELS.get(method, method or "Belum dipilih")
    robux = draft.get("robux_amount")
    total_idr = draft.get("total_idr")
    subtotal_idr = draft.get("subtotal_idr")
    admin_fee_idr = draft.get("admin_fee_idr")

    embed.add_field(name="Customer", value=f"<@{ticket.get('user_id')}> (`{ticket.get('username') or '-'}`)", inline=True)
    embed.add_field(name="Status Ticket", value=f"`{ticket.get('status', 'OPEN')}`", inline=True)
    embed.add_field(name="Revisi Draft", value=f"`Rev #{int(draft.get('revision_no') or 0)}`", inline=True)
    if draft.get("order_number"):
        order_val = f"`{draft['order_number']}`"
        if draft.get("order_url"):
            order_val = f"[`{draft['order_number']}`]({draft['order_url']})"
        embed.add_field(name="Order Number", value=order_val, inline=False)
    embed.add_field(name="Username Roblox", value=f"`{draft.get('roblox_username') or 'Belum diisi'}`", inline=True)
    embed.add_field(name="Metode", value=f"**{method_label}**", inline=True)
    embed.add_field(
        name="Jumlah Robux",
        value=f"**{format_robux_amount(int(robux))} Robux**" if robux else "Belum diisi",
        inline=True,
    )
    if total_idr:
        embed.add_field(
            name="Rincian Harga",
            value=(
                f"Subtotal: {format_rupiah(int(subtotal_idr or 0))}\n"
                f"Biaya Admin QRIS: {format_rupiah(int(admin_fee_idr or 0))}\n"
                f"**Total Bayar: {format_rupiah(int(total_idr))}**"
            ),
            inline=False,
        )
    if draft.get("payment_proof_url"):
        embed.add_field(name="Bukti Pembayaran", value=f"[Lihat Lampiran]({draft['payment_proof_url']})", inline=False)
    if extra_note:
        embed.add_field(name="Catatan", value=extra_note[:1000], inline=False)
    return embed


async def supersede_previous_qris_message(channel: discord.TextChannel, draft: dict, new_rev: int) -> None:
    """
    Marks any active prior QRIS message in the channel as SUPERSEDED when the customer
    changes nominal/method before paying, preventing accidental payment on the old QR.
    """
    prev_msg_id = draft.get("qris_message_id")
    if not prev_msg_id or draft.get("qris_status") != "ACTIVE":
        return
    try:
        old_msg = await channel.fetch_message(int(prev_msg_id))
        notice = f"⚠️ **[QRIS LAMA DIBATALKAN — Digantikan oleh Revisi #{new_rev}]** Jangan scan QR ini."
        old_embed = old_msg.embeds[0] if old_msg.embeds else None
        if old_embed:
            old_embed.color = discord.Color.red()
            old_embed.title = f"❌ [BATAL] {old_embed.title or 'QRIS Pembayaran'}"
            await old_msg.edit(content=notice, embed=old_embed)
        else:
            await old_msg.edit(content=notice)
    except Exception:
        pass


async def issue_qris_for_ticket_draft(
    channel: discord.TextChannel,
    guild: discord.Guild,
    draft: dict,
) -> dict:
    """
    Generates a fresh dynamic QRIS image based on the current deterministic draft,
    superseding any old active QRIS message first.
    """
    if draft.get("is_locked"):
        return {
            "ok": False,
            "error": "ORDER_LOCKED_AFTER_PAYMENT",
            "message": "Order sudah dikunci karena bukti pembayaran sudah masuk.",
        }

    subtotal_idr = int(draft.get("subtotal_idr") or 0)
    total_idr = int(draft.get("total_idr") or 0)
    if subtotal_idr <= 0 or total_idr <= 0:
        return {
            "ok": False,
            "error": "INCOMPLETE_DRAFT",
            "message": "Nominal order belum lengkap. Pastikan jumlah Robux & metode sudah ditentukan.",
        }

    gcfg = get_guild_config(guild.id) or {}
    static_qris = gcfg.get("static_qris")
    merchant_name = gcfg.get("merchant_name") or "MedusaBlox"
    if not static_qris:
        return {
            "ok": False,
            "error": "QRIS_NOT_CONFIGURED",
            "message": "QRIS server belum dikonfigurasi oleh admin.",
        }

    dynamic_payload = build_dynamic_qris_payload(static_qris, subtotal_idr)
    if not dynamic_payload:
        return {
            "ok": False,
            "error": "QRIS_BUILD_FAILED",
            "message": "Gagal membentuk QRIS dinamis dari payload server.",
        }

    rev_no = max(1, int(draft.get("revision_no") or 1))
    await supersede_previous_qris_message(channel, draft, rev_no)

    qr_buf = await asyncio.to_thread(
        generate_qris_image,
        dynamic_payload,
        total_idr,
        merchant_name,
        subtotal_idr,
    )
    filename = f"qris_rev{rev_no}_{total_idr}.png"
    file = discord.File(qr_buf, filename=filename)

    method_label = CALC_TYPE_LABELS.get(draft.get("method"), draft.get("method") or "-")
    order_number = draft.get("order_number")
    order_line = f"Order Number: `{order_number}`\n" if order_number else ""
    embed = discord.Embed(
        title=f"💳 QRIS Pembayaran — Revisi #{rev_no}",
        description=(
            f"{order_line}"
            f"**{format_robux_amount(int(draft.get('robux_amount') or 0))} Robux** (`{method_label}`)\n"
            f"Username Roblox: `{draft.get('roblox_username') or '-'}`\n\n"
            f"Subtotal: {format_rupiah(subtotal_idr)}\n"
            f"Biaya Admin QRIS: {format_rupiah(int(draft.get('admin_fee_idr') or 0))}\n"
            f"**Total Transfer: {format_rupiah(total_idr)}**\n\n"
            "Setelah transfer, **langsung kirim screenshot bukti pembayaran** di channel ini ya kak.\n"
            "*Ingin ubah nominal sebelum transfer? Klik **✏️ Ubah Order** atau tulis nominal barunya di chat.*"
        ),
        color=0x1A1F5E,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_image(url=f"attachment://{filename}")
    embed.set_footer(text=f"Merchant: {merchant_name} • Revisi #{rev_no}" + (f" • {order_number}" if order_number else ""))

    from .views import TicketQrisActionView

    sent_msg = await channel.send(embed=embed, file=file, view=TicketQrisActionView())
    store = get_ticket_store()
    updated_draft = await store.upsert_draft(
        channel.id,
        qris_message_id=str(sent_msg.id),
        qris_status="ACTIVE",
    )
    await store.update_ticket(channel.id, status="AWAITING_PAYMENT")
    return {
        "ok": True,
        "revision_no": rev_no,
        "total_idr": total_idr,
        "order_number": order_number,
        "qris_message_id": str(sent_msg.id),
        "draft": updated_draft,
    }


async def confirm_and_create_ticket_order(
    bot,
    channel: discord.TextChannel,
    guild: discord.Guild,
) -> dict:
    """
    Confirms the current deterministic draft, creates the official pending order
    on MedusaBlox (EXT-XXXXXXXX) via place_external_order, and issues the dynamic QRIS.
    Can be called from the 0-token Confirm button OR by the AI agent on customer confirmation.
    """
    store = get_ticket_store()
    draft = await store.get_draft(channel.id) or {}
    if int(draft.get("is_locked") or 0) == 1:
        return {
            "ok": False,
            "error": "ORDER_LOCKED_AFTER_PAYMENT",
            "message": "Order sudah dikunci karena bukti pembayaran sudah diterima.",
        }

    missing = get_missing_draft_slots(draft)
    if missing:
        return {
            "ok": False,
            "error": "MISSING_SLOTS",
            "missing_slots": missing,
            "message": f"Data pesanan belum lengkap: {', '.join(missing)}.",
        }

    # Ensure deterministic totals exist
    if not draft.get("total_idr"):
        quote = compute_deterministic_quote(str(draft["method"]), int(draft["robux_amount"]))
        if not quote.get("ok"):
            return quote
        draft = await store.upsert_draft(
            channel.id,
            revision_no=max(1, int(draft.get("revision_no") or 1)),
            unit_rate=quote["unit_rate"],
            subtotal_idr=quote["subtotal_idr"],
            admin_fee_idr=quote["admin_fee_idr"],
            total_idr=quote["total_idr"],
        )

    order_number = draft.get("order_number")
    order_url = draft.get("order_url")
    order_warning = None

    # Create official external order if not yet created for this active draft
    session = getattr(bot, "http_session", None)
    if not order_number and session is not None and not session.closed:
        try:
            resp = await place_external_order(
                session,
                username=str(draft["roblox_username"]),
                amount=int(draft["robux_amount"]),
                method=str(draft["method"]),
            )
            if isinstance(resp, dict) and resp.get("success") and isinstance(resp.get("data"), dict):
                order_number = str(resp["data"].get("order_number") or "").strip() or None
                order_url = str(resp["data"].get("order_url") or "").strip() or None
                if order_number:
                    draft = await store.upsert_draft(
                        channel.id,
                        order_number=order_number,
                        order_url=order_url,
                    )
            else:
                err_msg = (resp or {}).get("message") if isinstance(resp, dict) else "API tidak merespons"
                order_warning = f"Order web belum terbuat otomatis ({err_msg}), namun QRIS tetap diterbitkan."
        except Exception as e:
            order_warning = f"Order web sementara gagal dihubungi ({e}), namun QRIS tetap diterbitkan."

    qris_res = await issue_qris_for_ticket_draft(channel, guild, draft)
    if not qris_res.get("ok"):
        return qris_res

    return {
        "ok": True,
        "order_number": order_number,
        "order_url": order_url,
        "order_warning": order_warning,
        "revision_no": qris_res["revision_no"],
        "total_idr": qris_res["total_idr"],
        "message": (
            f"Order `{order_number}` & QRIS Revisi #{qris_res['revision_no']} "
            f"sebesar {format_rupiah(int(qris_res['total_idr']))} berhasil dibuat."
            if order_number
            else f"QRIS Revisi #{qris_res['revision_no']} sebesar {format_rupiah(int(qris_res['total_idr']))} berhasil dibuat."
        ),
    }


def _slugify_channel_name(username: str, suffix: str) -> str:
    clean = re.sub(r"[^a-z0-9]+", "-", (username or "user").lower()).strip("-")
    clean = clean[:18] or "customer"
    return f"ticket-{clean}-{suffix}"


async def create_ticket_channel(
    bot,
    guild: discord.Guild,
    member: discord.Member,
    initial_method: Optional[str] = None,
    initial_robux: Optional[int] = None,
    initial_username: Optional[str] = None,
    initial_note: Optional[str] = None,
) -> tuple[Optional[discord.TextChannel], str]:
    store = get_ticket_store()
    cfg = get_ticket_ai_config(guild.id)

    max_open = int(cfg.get("max_open_tickets_per_user") or 2)
    open_count = await store.count_open_tickets_for_user(guild.id, member.id)
    if open_count >= max_open:
        return None, f"Kamu sudah memiliki {open_count} ticket aktif (maksimal {max_open}). Selesaikan ticket sebelumnya dulu ya."

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        member: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
        ),
        guild.me: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            manage_channels=True,
            manage_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
        ),
    }
    for role in get_order_roles(guild):
        overwrites[role] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
        )

    category = None
    cat_id = cfg.get("ticket_category_id")
    if cat_id:
        maybe_cat = guild.get_channel(int(cat_id))
        if isinstance(maybe_cat, discord.CategoryChannel):
            category = maybe_cat

    suffix = str(now_ts())[-4:]
    ch_name = _slugify_channel_name(member.name, suffix)
    try:
        channel = await guild.create_text_channel(
            name=ch_name,
            category=category,
            overwrites=overwrites,
            topic=f"MedusaBlox Ticket • User: {member} ({member.id})",
            reason=f"Ticket dibuka oleh {member}",
        )
    except discord.Forbidden:
        return None, "Bot tidak memiliki izin `Manage Channels` untuk membuat channel ticket."
    except Exception as e:
        return None, f"Gagal membuat channel ticket: {e}"

    ticket = await store.create_ticket(channel.id, guild.id, member.id, str(member))

    # Apply optional initial form fields deterministically (zero LLM cost!)
    norm_method = normalize_order_method(initial_method)
    clean_rblx = sanitize_roblox_username(initial_username) if initial_username else None
    draft_updates = {}
    quote_note = None
    if clean_rblx:
        draft_updates["roblox_username"] = clean_rblx
    if norm_method:
        draft_updates["method"] = norm_method
    if initial_robux and initial_robux > 0:
        draft_updates["robux_amount"] = int(initial_robux)

    if norm_method and initial_robux and initial_robux > 0:
        quote = compute_deterministic_quote(norm_method, int(initial_robux))
        if quote.get("ok"):
            draft_updates.update(
                {
                    "revision_no": 1,
                    "unit_rate": quote["unit_rate"],
                    "subtotal_idr": quote["subtotal_idr"],
                    "admin_fee_idr": quote["admin_fee_idr"],
                    "total_idr": quote["total_idr"],
                }
            )
            await store.update_ticket(channel.id, status="QUOTED")
            ticket["status"] = "QUOTED"
            if quote.get("stock_warning"):
                quote_note = quote["stock_warning"]
        else:
            quote_note = quote.get("message")

    draft = await store.upsert_draft(channel.id, **draft_updates) if draft_updates else await store.get_draft(channel.id)

    from .views import TicketControlView

    welcome_text = cfg.get("welcome_message") or (
        "Halo kak! Silakan tulis jumlah Robux, metode order, dan username Roblox ya."
    )
    embed = discord.Embed(
        title="🎫 Ticket Order MedusaBlox",
        description=welcome_text,
        color=0xDE4397,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(
        name="Info Layanan",
        value=(
            f"• Jam Admin: `{cfg.get('work_hours_start', '09:00')}–{cfg.get('work_hours_end', '22:00')} WIB`\n"
            "• Mau ubah nominal sebelum bayar? Langsung tulis di chat, harga & QRIS akan dihitung ulang otomatis."
        ),
        inline=False,
    )
    if initial_note:
        embed.add_field(name="Catatan Awal Customer", value=initial_note[:500], inline=False)

    embeds_to_send = [embed]
    if draft_updates:
        confirm_note = (
            (f"⚠️ {quote_note}\n\n" if quote_note else "")
            + "Cek kembali detail pesanan di atas ya kak:\n"
            + "• Sudah benar? Klik **✅ Konfirmasi & Buat Order** (atau **Reply** pesan ini ketik `benar`).\n"
            + "• Mau ubah nominal/metode? Klik **✏️ Ubah Order**.\n"
            + "• Ada pertanyaan untuk AI CS? Klik **💬 Tanya / Chat AI** atau **Reply** pesan bot ini."
        )
        embeds_to_send.append(
            build_draft_summary_embed(
                ticket,
                draft,
                title="🧾 Konfirmasi Detail Pesanan",
                color=0x2ECC71,
                extra_note=confirm_note,
            )
        )

    role_mentions = " ".join(r.mention for r in get_order_roles(guild))
    mention_line = f"{member.mention}" + (f" {role_mentions}" if role_mentions else "")
    await channel.send(content=mention_line, embeds=embeds_to_send, view=TicketControlView())

    if initial_note:
        await store.append_message(channel.id, "user", f"[Catatan Awal Modal] {initial_note}", author_name=str(member))

    return channel, f"Ticket berhasil dibuat: {channel.mention}"


async def handle_proof_upload(
    bot,
    message: discord.Message,
    ticket: dict,
    image_url: str,
) -> None:
    await handle_proof_upload_from_url(
        bot=bot,
        channel=message.channel,
        author=message.author,
        ticket=ticket,
        image_url=image_url,
    )


async def handle_proof_upload_from_url(
    bot,
    channel: discord.TextChannel,
    author: discord.abc.User,
    ticket: dict,
    image_url: str,
) -> None:
    """
    Hard guardrail: When payment proof image arrives (via message attachment OR modal file upload),
    lock draft immediately, pause AI, and ping human admin with structured summary.
    AI NEVER marks paid/done.
    """
    store = get_ticket_store()
    debouncer = getattr(bot, "ticket_debouncer", None)
    if debouncer:
        debouncer.cancel_channel(channel.id)

    draft = await store.upsert_draft(
        channel.id,
        payment_proof_url=image_url,
        qris_status="LOCKED",
        is_locked=1,
    )
    updated_ticket = await store.update_ticket(
        channel.id,
        status="PROOF_UPLOADED",
        ai_paused=1,
        escalated_reason="Bukti pembayaran diterima (menunggu verifikasi admin)",
    )
    await store.append_message(
        channel.id,
        "user",
        f"[Upload Bukti Pembayaran] {image_url}",
        author_name=str(author),
    )

    role_mentions = " ".join(r.mention for r in get_order_roles(channel.guild))
    summary_embed = build_draft_summary_embed(
        updated_ticket or ticket,
        draft,
        title="✅ Bukti Pembayaran Diterima — Menunggu Verifikasi Admin",
        color=0xF59E0B,
        extra_note=(
            "Draft order sudah **dikunci** agar nominal tidak berubah setelah transfer. "
            "Admin akan memverifikasi mutasi pembayaran dan memproses pengiriman Robux."
        ),
    )
    summary_embed.set_image(url=image_url)
    await channel.send(
        content=f"Terima kasih kak {author.mention}! Bukti pembayaran sudah kami terima dan masuk antrean verifikasi admin. {role_mentions}".strip(),
        embed=summary_embed,
    )

    await _sync_ticket_summary_to_web(bot, updated_ticket or ticket, draft, closed=False)


async def escalate_ticket(
    bot,
    channel: discord.TextChannel,
    reason: str,
    notify_customer: bool = True,
) -> None:
    store = get_ticket_store()
    debouncer = getattr(bot, "ticket_debouncer", None)
    if debouncer:
        debouncer.cancel_channel(channel.id)

    ticket = await store.update_ticket(
        channel.id,
        status="ESCALATED_ADMIN",
        ai_paused=1,
        escalated_reason=reason[:250],
    )
    draft = await store.get_draft(channel.id)
    if not ticket:
        return

    role_mentions = " ".join(r.mention for r in get_order_roles(channel.guild))
    embed = build_draft_summary_embed(
        ticket,
        draft,
        title="🔔 Eskalasi ke Admin",
        color=0xEF4444,
        extra_note=f"Alasan: {reason}",
    )
    if notify_customer:
        await channel.send(
            content=f"{role_mentions} Ticket ini diteruskan ke admin ya kak. Mohon ditunggu sebentar.".strip(),
            embed=embed,
        )
    else:
        await channel.send(content=role_mentions or None, embed=embed)

    await _sync_ticket_summary_to_web(bot, ticket, draft, closed=False)


async def close_ticket_channel(
    bot,
    channel: discord.TextChannel,
    closed_by: discord.abc.User,
    reason: str = "Diselesaikan",
) -> None:
    store = get_ticket_store()
    debouncer = getattr(bot, "ticket_debouncer", None)
    if debouncer:
        debouncer.cancel_channel(channel.id)

    ticket = await store.get_ticket(channel.id)
    if not ticket:
        await channel.send("❌ Channel ini tidak terdaftar sebagai ticket `medusa-bot`.")
        return

    draft = await store.get_draft(channel.id)
    messages = await store.get_all_messages(channel.id, limit=120)
    updated_ticket = await store.update_ticket(
        channel.id,
        status="CLOSED",
        ai_paused=1,
        closed_at=now_ts(),
    )

    lines = [
        f"MedusaBlox Ticket Transcript — #{channel.name} (ID: {channel.id})",
        f"Customer: {ticket.get('username')} ({ticket.get('user_id')})",
        f"Closed by: {closed_by} • Reason: {reason}",
        f"AI Turns: {ticket.get('ai_turn_count', 0)} • Est Cost: ${float(ticket.get('estimated_cost_usd') or 0):.5f}",
        "-" * 60,
    ]
    for msg in messages:
        dt = datetime.fromtimestamp(int(msg["created_at"]), tz=timezone.utc)
        who = msg.get("author_name") or msg.get("role", "unknown")
        lines.append(f"[{format_datetime_gmt7(dt)}] {who}: {msg.get('content', '')}")
    transcript_text = "\n".join(lines)

    # Post summary + transcript to configured log channel
    cfg = get_ticket_ai_config(channel.guild.id)
    log_channel_id = cfg.get("ticket_log_channel_id")
    if log_channel_id:
        log_ch = channel.guild.get_channel(int(log_channel_id))
        if isinstance(log_ch, discord.TextChannel):
            try:
                log_embed = build_draft_summary_embed(
                    updated_ticket or ticket,
                    draft,
                    title=f"📁 Ticket Ditutup — #{channel.name}",
                    color=0x64748B,
                    extra_note=f"Ditutup oleh: {closed_by} ({reason}) • AI Turns: {ticket.get('ai_turn_count', 0)}",
                )
                txt_file = discord.File(
                    io.BytesIO(transcript_text.encode("utf-8")),
                    filename=f"transcript-{channel.name}.txt",
                )
                await log_ch.send(embed=log_embed, file=txt_file)
            except Exception as e:
                print(f"⚠️ Gagal kirim transcript ke log channel: {e}")

    await _sync_ticket_summary_to_web(
        bot,
        updated_ticket or ticket,
        draft,
        closed=True,
        transcript_excerpt=transcript_text[-3500:],
    )

    await channel.send("🔒 Ticket akan ditutup dan channel dihapus dalam 5 detik. Terima kasih sudah order di MedusaBlox!")
    await asyncio.sleep(5)
    try:
        await channel.delete(reason=f"Ticket ditutup oleh {closed_by}: {reason}")
    except Exception as e:
        print(f"⚠️ Gagal hapus channel ticket {channel.id}: {e}")


async def _sync_ticket_summary_to_web(
    bot,
    ticket: dict,
    draft: Optional[dict],
    closed: bool,
    transcript_excerpt: Optional[str] = None,
) -> None:
    session = getattr(bot, "http_session", None)
    if session is None or session.closed:
        return

    opened_iso = (
        datetime.fromtimestamp(int(ticket["created_at"]), tz=timezone.utc).isoformat()
        if ticket.get("created_at")
        else None
    )
    closed_iso = (
        datetime.fromtimestamp(int(ticket["closed_at"]), tz=timezone.utc).isoformat()
        if closed and ticket.get("closed_at")
        else None
    )
    payload = {
        "guild_id": str(ticket["guild_id"]),
        "channel_id": str(ticket["channel_id"]),
        "discord_user_id": str(ticket.get("user_id") or ""),
        "discord_username": ticket.get("username"),
        "final_status": ticket.get("status", "CLOSED"),
        "final_draft": {
            "revision_no": int(draft.get("revision_no") or 0) if draft else 0,
            "roblox_username": draft.get("roblox_username") if draft else None,
            "method": draft.get("method") if draft else None,
            "robux_amount": draft.get("robux_amount") if draft else None,
            "total_idr": draft.get("total_idr") if draft else None,
            "is_locked": bool(draft.get("is_locked")) if draft else False,
        },
        "ai_turns": int(ticket.get("ai_turn_count") or 0),
        "prompt_tokens": int(ticket.get("prompt_tokens") or 0),
        "completion_tokens": int(ticket.get("completion_tokens") or 0),
        "estimated_cost_usd": float(ticket.get("estimated_cost_usd") or 0.0),
        "escalated_reason": ticket.get("escalated_reason"),
        "transcript_excerpt": transcript_excerpt,
        "opened_at": opened_iso,
        "closed_at": closed_iso,
    }
    asyncio.create_task(push_ticket_summary(session, payload))
