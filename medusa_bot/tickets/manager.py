import asyncio
import io
import math
import re
from datetime import datetime, timezone
from typing import Optional

import discord

from ..config import (
    CALC_RATES,
    get_admin_fee_rate,
    get_calc_min_robux,
    get_calc_rates,
    get_guild_config,
    get_ticket_ai_config,
    get_ticket_support_role_ids,
)
from ..helpers import (
    build_dynamic_qris_payload,
    calculate_qris_admin_fee,
    calculate_qris_total_with_admin_fee,
    format_datetime_gmt7,
    format_rupiah,
    generate_qris_image,
    get_message_image_url,
    parse_robux_amount_input,
    place_external_order,
    sanitize_roblox_username,
    upload_payment_proof,
)
from ..remote_sync import push_ticket_summary
from ..stock import format_robux_amount, load_stock_info
from .store import get_ticket_store, now_ts

SELF_ORDER_METHODS = ("group", "send", "gamepass")

SELF_ORDER_METHOD_LABELS = {
    "group": "Via Commun / Group Payout",
    "send": "Via Send",
    "gamepass": "Gamepass",
}

METHOD_ALIASES = {
    "group": "group",
    "commun": "group",
    "via commun": "group",
    "instant": "group",
    "instant group": "group",
    "group payout": "group",
    "group_payout": "group",
    "group_fund": "group",
    "via commun / group payout": "group",
    "gp": "gamepass",
    "gamepass": "gamepass",
    "game pass": "gamepass",
    "send": "send",
    "via send": "send",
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
    mapped = METHOD_ALIASES.get(cleaned)
    return mapped if mapped in SELF_ORDER_METHODS else None


def parse_ticket_amount_and_currency(
    raw_value: str,
    selected_currency: Optional[str] = None,
) -> Optional[tuple[str, int]]:
    """
    Parses customer input in either Robux or IDR:
    - Explicit IDR suffixes/prefixes ('50rb', '50ribu', 'Rp50.000', '50000idr', '50k idr') -> ('idr', amount_idr)
    - Explicit Robux suffixes ('1000rbx', '1000 robux', '1000r') -> ('robux', amount_robux)
    - Plain numbers ('1000', '50000', '1.5k') -> follows selected_currency ('idr' or 'robux', default 'robux')
    """
    text = str(raw_value or "").strip().lower()
    if not text:
        return None

    currency = "idr" if str(selected_currency or "").strip().lower() == "idr" else "robux"
    compact = re.sub(r"\s+", "", text)

    # Detect explicit IDR markers (override dropdown if user explicitly typed rb/rp/idr)
    has_idr_marker = (
        compact.startswith(("rp", "idr"))
        or compact.endswith(("rb", "ribu", "idr", "rp"))
        or ("idr" in compact)
    )
    has_robux_marker = compact.endswith(("robux", "rbux", "rbx", "r$"))

    if has_idr_marker and not has_robux_marker:
        currency = "idr"
    elif has_robux_marker:
        currency = "robux"

    if currency == "idr":
        cleaned = compact
        cleaned = re.sub(r"^(rp\.?|idr)", "", cleaned)
        cleaned = re.sub(r"(idr|rp)$", "", cleaned)
        multiplier = 1
        if cleaned.endswith("ribu"):
            cleaned = cleaned[:-4]
            multiplier = 1000
        elif cleaned.endswith("rb"):
            cleaned = cleaned[:-2]
            multiplier = 1000
        elif cleaned.endswith("k"):
            cleaned = cleaned[:-1]
            multiplier = 1000
        elif cleaned.endswith("jt"):
            cleaned = cleaned[:-2]
            multiplier = 1_000_000

        if multiplier > 1:
            num_str = cleaned.replace(",", ".")
            try:
                val = float(num_str)
                amount_idr = int(round(val * multiplier))
                return ("idr", amount_idr) if amount_idr > 0 else None
            except ValueError:
                return None

        digits = cleaned.replace(".", "").replace(",", "")
        if digits.isdigit() and int(digits) > 0:
            return ("idr", int(digits))
        return None

    parsed_robux = parse_robux_amount_input(raw_value)
    if parsed_robux and parsed_robux > 0:
        return ("robux", int(parsed_robux))
    return None


def compute_deterministic_quote(method: str, robux_amount: int) -> dict:
    """
    Deterministic Robux -> IDR + QRIS admin fee pricing for Via Commun, Via Send, Gamepass.
    """
    if method not in SELF_ORDER_METHODS:
        return {
            "ok": False,
            "error": "INVALID_METHOD",
            "message": "Metode tidak valid. Pilih: Via Commun / Group Payout, Via Send, atau Gamepass.",
        }

    rates = get_calc_rates()
    min_robux = get_calc_min_robux()
    if robux_amount < min_robux:
        return {
            "ok": False,
            "error": "BELOW_MINIMUM",
            "message": f"Minimal order adalah **{format_robux_amount(min_robux)} Robux** ya kak.",
            "min_robux": min_robux,
        }

    unit_rate_per_1k = int(rates.get(method, CALC_RATES.get(method, 0)))
    if unit_rate_per_1k <= 0:
        return {
            "ok": False,
            "error": "INVALID_RATE",
            "message": "Rate metode belum dikonfigurasi oleh admin.",
        }

    subtotal_idr = int(math.ceil(robux_amount * unit_rate_per_1k / 1000))
    admin_fee_idr = int(calculate_qris_admin_fee(subtotal_idr))
    total_idr = int(calculate_qris_total_with_admin_fee(subtotal_idr))

    stock = load_stock_info()
    stock_key = METHOD_TO_STOCK_KEY.get(method)
    available_stock = int(stock.get(stock_key, 0)) if stock_key else None
    stock_warning = None
    label = SELF_ORDER_METHOD_LABELS.get(method, method)
    if available_stock is not None and available_stock > 0 and robux_amount > available_stock:
        stock_warning = (
            f"Stok tercatat untuk **{label}** saat ini {format_robux_amount(available_stock)} Robux "
            f"(kurang dari {format_robux_amount(robux_amount)} Robux). Klik Panggil Admin kalau mau cek ketersediaan dulu ya."
        )
    elif available_stock is not None and available_stock == 0:
        stock_warning = f"Stok tercatat untuk **{label}** saat ini 0 — boleh klik Panggil Admin untuk konfirmasi stok ya kak."

    return {
        "ok": True,
        "method": method,
        "method_label": label,
        "robux_amount": int(robux_amount),
        "unit_rate": unit_rate_per_1k,
        "admin_fee_rate": get_admin_fee_rate(),
        "subtotal_idr": subtotal_idr,
        "admin_fee_idr": admin_fee_idr,
        "total_idr": total_idr,
        "available_stock": available_stock,
        "stock_warning": stock_warning,
        "conversion_note": None,
    }


def compute_quote_from_user_input(
    method: str,
    raw_amount: str,
    selected_currency: Optional[str] = None,
) -> dict:
    """
    Converts either Robux or IDR input into an exact deterministic quote
    for Via Commun, Via Send, or Gamepass.
    """
    if method not in SELF_ORDER_METHODS:
        return {
            "ok": False,
            "message": "Metode tidak valid. Pilih: Via Commun / Group Payout, Via Send, atau Gamepass.",
        }

    parsed = parse_ticket_amount_and_currency(raw_amount, selected_currency)
    if not parsed:
        return {
            "ok": False,
            "message": "Format nominal nggak kebaca nih kak. Contoh: `1000rbx` / `500` (Robux) atau `50rb` / `50000` (IDR).",
        }

    unit, value = parsed
    rates = get_calc_rates()
    min_robux = get_calc_min_robux()
    unit_rate_per_1k = int(rates.get(method, CALC_RATES.get(method, 0)))

    if unit == "idr":
        if unit_rate_per_1k <= 0:
            return {"ok": False, "message": "Rate metode belum dikonfigurasi."}
        robux_amount = int(math.floor(value * 1000 / unit_rate_per_1k))
        if robux_amount < min_robux:
            min_idr_needed = int(math.ceil(min_robux * unit_rate_per_1k / 1000))
            return {
                "ok": False,
                "message": (
                    f"Budget **{format_rupiah(value)}** baru dapat `{robux_amount} Robux` "
                    f"(minimal **{format_robux_amount(min_robux)} Robux** ≈ **{format_rupiah(min_idr_needed)}** "
                    f"untuk {SELF_ORDER_METHOD_LABELS[method]})."
                ),
            }
        quote = compute_deterministic_quote(method, robux_amount)
        if quote.get("ok"):
            quote["conversion_note"] = (
                f"Konversi otomatis dari budget **{format_rupiah(value)}** → **{format_robux_amount(robux_amount)} Robux**"
            )
        return quote

    return compute_deterministic_quote(method, value)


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


def get_ticket_support_roles(guild: Optional[discord.Guild]) -> list[discord.Role]:
    if not guild:
        return []
    roles: list[discord.Role] = []
    for role_id in get_ticket_support_role_ids(guild.id):
        role = guild.get_role(int(role_id))
        if role:
            roles.append(role)
    return roles


def is_staff_member(member: discord.abc.User, guild: Optional[discord.Guild]) -> bool:
    if not guild or not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator or member.guild_permissions.manage_channels:
        return True
    role_ids = set(get_ticket_support_role_ids(guild.id))
    return any(r.id in role_ids for r in member.roles)


def build_draft_summary_embed(
    ticket: dict,
    draft: Optional[dict],
    title: str = "🧾 Ringkasan Pesanan",
    color: int = 0x2ECC71,
    extra_note: Optional[str] = None,
) -> discord.Embed:
    draft = draft or {}
    embed = discord.Embed(title=title, color=color, timestamp=datetime.now(timezone.utc))
    method = draft.get("method")
    method_label = SELF_ORDER_METHOD_LABELS.get(method, method or "Belum dipilih")
    robux = draft.get("robux_amount")
    total_idr = draft.get("total_idr")
    subtotal_idr = draft.get("subtotal_idr")
    admin_fee_idr = draft.get("admin_fee_idr")

    embed.add_field(name="Customer", value=f"<@{ticket.get('user_id')}> (`{ticket.get('username') or '-'}`)", inline=True)
    embed.add_field(name="Status", value=f"`{ticket.get('status', 'OPEN')}`", inline=True)
    embed.add_field(name="Revisi", value=f"`Rev #{int(draft.get('revision_no') or 0)}`", inline=True)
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
        embed.add_field(name="Next Step", value=extra_note[:1000], inline=False)
    return embed


async def supersede_previous_qris_message(channel: discord.TextChannel, draft: dict, new_rev: int) -> None:
    prev_msg_id = draft.get("qris_message_id")
    if not prev_msg_id or draft.get("qris_status") != "ACTIVE":
        return
    try:
        old_msg = await channel.fetch_message(int(prev_msg_id))
        notice = f"⚠️ **[QRIS LAMA DIBATALKAN — Diganti Revisi #{new_rev}]** Jangan scan QR yang ini ya kak!"
        old_embed = old_msg.embeds[0] if old_msg.embeds else None
        if old_embed:
            old_embed.color = discord.Color.red()
            old_embed.title = f"❌ [BATAL] {old_embed.title or 'QRIS Pembayaran'}"
            await old_msg.edit(content=notice, embed=old_embed, view=None)
        else:
            await old_msg.edit(content=notice, view=None)
    except Exception:
        pass


async def issue_qris_for_ticket_draft(
    channel: discord.TextChannel,
    guild: discord.Guild,
    draft: dict,
) -> dict:
    if draft.get("is_locked"):
        return {
            "ok": False,
            "error": "ORDER_LOCKED_AFTER_PAYMENT",
            "message": "Order udah dikunci soalnya bukti pembayaran udah masuk ya kak.",
        }

    subtotal_idr = int(draft.get("subtotal_idr") or 0)
    total_idr = int(draft.get("total_idr") or 0)
    if subtotal_idr <= 0 or total_idr <= 0:
        return {
            "ok": False,
            "error": "INCOMPLETE_DRAFT",
            "message": "Nominal order belum lengkap. Klik Ubah Order dulu ya kak.",
        }

    gcfg = get_guild_config(guild.id) or {}
    static_qris = gcfg.get("static_qris")
    merchant_name = gcfg.get("merchant_name") or "MedusaBlox"
    if not static_qris:
        return {
            "ok": False,
            "error": "QRIS_NOT_CONFIGURED",
            "message": "QRIS server belum disetup admin nih. Klik Panggil Admin ya kak.",
        }

    dynamic_payload = build_dynamic_qris_payload(static_qris, subtotal_idr)
    if not dynamic_payload:
        return {
            "ok": False,
            "error": "QRIS_BUILD_FAILED",
            "message": "Gagal generate QRIS dinamis. Klik Panggil Admin ya kak.",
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

    method_label = SELF_ORDER_METHOD_LABELS.get(draft.get("method"), draft.get("method") or "-")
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
            "Udah beres transfer? Langsung klik **📸 Upload Bukti Bayar** di bawah ya kak! 🔥\n"
            "*Berubah pikiran sebelum transfer? Klik **✏️ Ubah Nominal** aja, QRIS ini bakal otomatis kebatalin.*"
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
    store = get_ticket_store()
    draft = await store.get_draft(channel.id) or {}
    if int(draft.get("is_locked") or 0) == 1:
        return {
            "ok": False,
            "error": "ORDER_LOCKED_AFTER_PAYMENT",
            "message": "Order udah dikunci karena bukti pembayaran sudah diterima.",
        }

    missing = get_missing_draft_slots(draft)
    if missing:
        return {
            "ok": False,
            "error": "MISSING_SLOTS",
            "missing_slots": missing,
            "message": f"Data pesanan belum lengkap: {', '.join(missing)}.",
        }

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
                order_warning = f"Order web belum terbuat otomatis ({err_msg}), tapi QRIS tetap terbit ya kak."
        except Exception as e:
            order_warning = f"Order web sementara gagal dihubungi ({e}), tapi QRIS tetap terbit ya kak."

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
            f"Gas! Order `{order_number}` & QRIS Revisi #{qris_res['revision_no']} "
            f"({format_rupiah(int(qris_res['total_idr']))}) udah siap di bawah."
            if order_number
            else f"Gas! QRIS Revisi #{qris_res['revision_no']} ({format_rupiah(int(qris_res['total_idr']))}) udah siap di bawah."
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
    initial_method: str,
    initial_robux: int,
    initial_username: str,
    conversion_note: Optional[str] = None,
) -> tuple[Optional[discord.TextChannel], str]:
    store = get_ticket_store()
    cfg = get_ticket_ai_config(guild.id)

    max_open = int(cfg.get("max_open_tickets_per_user") or 2)
    open_count = await store.count_open_tickets_for_user(guild.id, member.id)
    if open_count >= max_open:
        return None, f"Kamu masih punya {open_count} ticket aktif nih (maks {max_open}). Selesaiin ticket sebelumnya dulu ya kak!"

    support_roles = get_ticket_support_roles(guild)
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
    for role in support_roles:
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
            topic=f"MedusaBlox Self-Order • User: {member} ({member.id})",
            reason=f"Ticket dibuka oleh {member}",
        )
    except discord.Forbidden:
        return None, "Bot tidak punya izin `Manage Channels` untuk membuat channel ticket."
    except Exception as e:
        return None, f"Gagal membuat channel ticket: {e}"

    ticket = await store.create_ticket(channel.id, guild.id, member.id, str(member))

    quote = compute_deterministic_quote(initial_method, int(initial_robux))
    draft_updates = {
        "revision_no": 1,
        "roblox_username": sanitize_roblox_username(initial_username) or initial_username,
        "method": initial_method,
        "robux_amount": int(initial_robux),
    }
    quote_warning = None
    if quote.get("ok"):
        draft_updates.update(
            {
                "unit_rate": quote["unit_rate"],
                "subtotal_idr": quote["subtotal_idr"],
                "admin_fee_idr": quote["admin_fee_idr"],
                "total_idr": quote["total_idr"],
            }
        )
        await store.update_ticket(channel.id, status="QUOTED")
        ticket["status"] = "QUOTED"
        quote_warning = quote.get("stock_warning")
    else:
        quote_warning = quote.get("message")

    draft = await store.upsert_draft(channel.id, **draft_updates)

    from .views import TicketControlView

    welcome_text = cfg.get("welcome_message") or (
        "Yo kak! 👋 Welcome di ticket self-order MedusaBlox. Cek detail pesanan kamu di bawah ya—"
        "kalau udah pas tinggal klik **Konfirmasi & Buat Order**, scan QRIS, terus upload bukti TF. Sat-set anti ribet! ⚡"
    )
    embed = discord.Embed(
        title="🎫 Self-Order Ticket — MedusaBlox",
        description=welcome_text,
        color=0xDE4397,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(
        name="Jam Admin",
        value=(
            f"`{cfg.get('work_hours_start', '05:00')}–{cfg.get('work_hours_end', '22:00')} WIB` "
            "*(Di luar jam ini tetap bisa checkout & bayar, Robux langsung masuk antrean prioritas pas admin online!)*"
        ),
        inline=False,
    )

    note_parts = []
    if conversion_note:
        note_parts.append(f"💱 {conversion_note}")
    if quote_warning:
        note_parts.append(f"⚠️ {quote_warning}")
    note_parts.append(
        "• Udah bener semua? Langsung klik **✅ Konfirmasi & Buat Order** buat dapet QRIS!\n"
        "• Salah nominal / mau ganti metode? Klik **✏️ Ubah Order**.\n"
        "• Butuh bantuan langsung? Klik **🙋 Panggil Admin**."
    )

    summary_embed = build_draft_summary_embed(
        ticket,
        draft,
        title="🧾 Cek Detail Pesanan Kamu",
        color=0x2ECC71,
        extra_note="\n".join(note_parts),
    )

    role_mentions = " ".join(r.mention for r in support_roles)
    mention_line = f"{member.mention}" + (f" {role_mentions}" if role_mentions else "")
    await channel.send(content=mention_line, embeds=[embed, summary_embed], view=TicketControlView())

    return channel, f"Ticket kamu udah siap di {channel.mention} — yuk langsung konfirmasi! ⚡"


async def handle_ticket_channel_message(bot, message: discord.Message) -> bool:
    """
    Lightweight non-AI listener inside ticket channels:
    - Records message text to SQLite for transcript export on close
    - Detects payment proof images if customer attaches one directly (when visible)
    """
    if not message or not message.guild or not message.author or message.author.bot:
        return False
    if not isinstance(message.channel, discord.TextChannel):
        return False

    store = get_ticket_store()
    ticket = await store.get_ticket(message.channel.id)
    if not ticket or ticket.get("status") == "CLOSED":
        return False

    is_owner = str(message.author.id) == str(ticket.get("user_id"))
    content = (message.content or "").strip()

    if is_owner:
        image_url = get_message_image_url(message)
        if image_url and ticket.get("status") in ("AWAITING_PAYMENT", "QUOTED"):
            await handle_proof_upload_from_url(bot, message.channel, message.author, ticket, image_url)
            return True
        if content:
            await store.append_message(message.channel.id, "user", content, author_name=str(message.author))
        return True

    if is_staff_member(message.author, message.guild):
        await store.update_ticket(message.channel.id, last_admin_msg_at=now_ts())
        if content:
            await store.append_message(message.channel.id, "admin", content, author_name=str(message.author))
        return True

    return True


async def handle_proof_upload_from_url(
    bot,
    channel: discord.TextChannel,
    author: discord.abc.User,
    ticket: dict,
    image_url: str,
) -> tuple[bool, str]:
    store = get_ticket_store()
    existing_draft = await store.get_draft(channel.id) or {}
    session = getattr(bot, "http_session", None)

    order_number = (existing_draft.get("order_number") or "").strip() or None
    order_url = existing_draft.get("order_url")
    sync_error = None
    web_paid_synced = False

    # If customer uploaded proof before clicking Konfirmasi, auto-create the web order first
    if (
        not order_number
        and session is not None
        and not session.closed
        and existing_draft.get("roblox_username")
        and existing_draft.get("robux_amount")
    ):
        try:
            order_resp = await place_external_order(
                session,
                username=str(existing_draft["roblox_username"]),
                amount=int(existing_draft["robux_amount"]),
                method=str(existing_draft.get("method") or "group"),
            )
            if isinstance(order_resp, dict) and order_resp.get("success") and isinstance(order_resp.get("data"), dict):
                order_number = str(order_resp["data"].get("order_number") or "").strip() or None
                order_url = str(order_resp["data"].get("order_url") or "").strip() or None
            else:
                err = (order_resp or {}).get("message") if isinstance(order_resp, dict) else "API order tidak merespons"
                sync_error = f"Gagal auto-create order di web: {err}"
        except Exception as e:
            sync_error = f"Gagal auto-create order di web: {e}"

    # Upload payment proof image to MedusaBlox Laravel & update order status -> paid
    if order_number and session is not None and not session.closed:
        try:
            upload_resp = await upload_payment_proof(
                session,
                order_number=order_number,
                image_url=image_url,
                status="paid",
            )
            if isinstance(upload_resp, dict) and upload_resp.get("success"):
                web_paid_synced = True
            else:
                err = (upload_resp or {}).get("message") if isinstance(upload_resp, dict) else "Gagal upload bukti ke web"
                sync_error = f"Bukti belum tersimpan di web ({err})"
        except Exception as e:
            sync_error = f"Error upload bukti ke web: {e}"
    elif not order_number and not sync_error:
        sync_error = "Order Number belum terbuat (pastikan klik Konfirmasi & Buat Order)."

    draft = await store.upsert_draft(
        channel.id,
        order_number=order_number,
        order_url=order_url,
        payment_proof_url=image_url,
        qris_status="LOCKED",
        is_locked=1,
    )
    updated_ticket = await store.update_ticket(
        channel.id,
        status="PROOF_UPLOADED",
        ai_paused=1,
        escalated_reason=(
            f"Bukti bayar tersimpan & order {order_number} -> PAID"
            if web_paid_synced
            else f"Bukti bayar diterima ({sync_error or 'perlu cek manual'})"
        ),
    )
    await store.append_message(
        channel.id,
        "user",
        f"[Upload Bukti Pembayaran] {image_url}",
        author_name=str(author),
    )

    role_mentions = " ".join(r.mention for r in get_ticket_support_roles(channel.guild))
    if web_paid_synced:
        embed_title = f"✅ Bukti TF Tersimpan — Order `{order_number}` PAID"
        embed_color = 0x2ECC71
        note_text = (
            f"Bukti pembayaran udah tersimpan di sistem MedusaBlox & status order **`{order_number}`** "
            "otomatis berubah jadi **`PAID`**! 🎉\n"
            "Order kamu udah dikunci — tim admin bakal langsung proses kirim Robux-nya ya kak!"
        )
    else:
        embed_title = "⚠️ Bukti TF Masuk — Perlu Cek Sync Web"
        embed_color = 0xF59E0B
        note_text = (
            f"Bukti pembayaran diterima di Discord, tapi gagal sync otomatis ke web: `{sync_error}`.\n"
            "Tim admin/support bakal bantu verifikasi manual ya kak!"
        )

    summary_embed = build_draft_summary_embed(
        updated_ticket or ticket,
        draft,
        title=embed_title,
        color=embed_color,
        extra_note=note_text,
    )
    summary_embed.set_image(url=image_url)
    await channel.send(
        content=f"Mantap kak {author.mention}! Bukti pembayaran udah diterima. {role_mentions}".strip(),
        embed=summary_embed,
    )

    await _sync_ticket_summary_to_web(bot, updated_ticket or ticket, draft, closed=False)

    if web_paid_synced:
        return True, f"Bukti pembayaran tersimpan & status order `{order_number}` otomatis berubah jadi **PAID**! 🎉"
    return False, f"Bukti masuk ke ticket Discord, tapi sync ke web gagal: {sync_error}"


async def escalate_ticket(
    bot,
    channel: discord.TextChannel,
    reason: str,
    notify_customer: bool = True,
) -> None:
    store = get_ticket_store()
    ticket = await store.update_ticket(
        channel.id,
        status="ESCALATED_ADMIN",
        ai_paused=1,
        escalated_reason=reason[:250],
    )
    draft = await store.get_draft(channel.id)
    if not ticket:
        return

    role_mentions = " ".join(r.mention for r in get_ticket_support_roles(channel.guild))
    embed = build_draft_summary_embed(
        ticket,
        draft,
        title="🔔 Panggil Admin / Support",
        color=0xEF4444,
        extra_note=f"Alasan: {reason}",
    )
    if notify_customer:
        await channel.send(
            content=f"{role_mentions} Admin udah dipanggil ya kak, ditunggu sebentar!".strip(),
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
    ticket = await store.get_ticket(channel.id)
    if not ticket:
        await channel.send("❌ Channel ini bukan ticket aktif `medusa-bot`.")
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
        "-" * 60,
    ]
    for msg in messages:
        dt = datetime.fromtimestamp(int(msg["created_at"]), tz=timezone.utc)
        who = msg.get("author_name") or msg.get("role", "unknown")
        lines.append(f"[{format_datetime_gmt7(dt)}] {who}: {msg.get('content', '')}")
    transcript_text = "\n".join(lines)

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
                    extra_note=f"Ditutup oleh: {closed_by} ({reason})",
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

    await channel.send("🔒 Ticket bakal ditutup dalam 5 detik. Makasih banyak udah order di MedusaBlox kak! ✨")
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
            "order_number": draft.get("order_number") if draft else None,
            "roblox_username": draft.get("roblox_username") if draft else None,
            "method": draft.get("method") if draft else None,
            "robux_amount": draft.get("robux_amount") if draft else None,
            "total_idr": draft.get("total_idr") if draft else None,
            "is_locked": bool(draft.get("is_locked")) if draft else False,
        },
        "ai_turns": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "estimated_cost_usd": 0.0,
        "escalated_reason": ticket.get("escalated_reason"),
        "transcript_excerpt": transcript_excerpt,
        "opened_at": opened_iso,
        "closed_at": closed_iso,
    }
    asyncio.create_task(push_ticket_summary(session, payload))
