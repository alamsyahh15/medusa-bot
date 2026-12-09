import asyncio
import io
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord

from ..config import (
    CALC_RATES,
    delete_rating_session,
    get_admin_fee_rate,
    get_calc_min_robux,
    get_calc_rates,
    get_guild_config,
    get_next_rating_order_id,
    get_ticket_ai_config,
    get_ticket_support_role_ids,
    save_rating_session,
)
from ..helpers import (
    build_dynamic_qris_payload,
    build_roblox_group_share_url,
    calculate_bulk_discounted_subtotal,
    calculate_qris_admin_fee,
    calculate_qris_total_with_admin_fee,
    convert_idr_to_robux_with_bulk_discount,
    format_bank_transfer_accounts_block,
    format_copy_codeblock,
    format_datetime_gmt7,
    format_discount_percent,
    format_remaining_time,
    format_rupiah,
    generate_qris_image,
    get_configured_roblox_groups,
    get_group_membership,
    get_message_image_url,
    is_bank_transfer_eligible,
    lookup_roblox_user,
    make_dynamic_qris,
    parse_merchant_name_from_qris_payload,
    parse_robux_amount_input,
    place_external_order,
    sanitize_roblox_username,
    upload_payment_proof,
)
from ..remote_sync import mark_web_order_done, push_ticket_summary
from ..server_tag import sync_member_server_tag_role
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


def compute_deterministic_quote(
    method: str,
    robux_amount: int,
    has_server_tag: bool = False,
) -> dict:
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

    pricing = calculate_bulk_discounted_subtotal(
        int(robux_amount),
        unit_rate_per_1k,
        has_server_tag=bool(has_server_tag),
    )
    base_subtotal_idr = int(pricing["base_subtotal_idr"])
    discount_percent = float(pricing["discount_percent"])
    discount_idr = int(pricing["discount_idr"])
    subtotal_idr = int(pricing["subtotal_idr"])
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
        "base_subtotal_idr": base_subtotal_idr,
        "discount_percent": discount_percent,
        "discount_idr": discount_idr,
        "is_custom_rate": bool(pricing["is_custom_rate"]),
        "rate_note": pricing["rate_note"],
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
    has_server_tag: bool = False,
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
        robux_amount, is_disc = convert_idr_to_robux_with_bulk_discount(
            value,
            unit_rate_per_1k,
            round_up=False,
            has_server_tag=bool(has_server_tag),
        )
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
        quote = compute_deterministic_quote(method, robux_amount, has_server_tag=bool(has_server_tag))
        if quote.get("ok"):
            disc_suffix = (
                f" *(termasuk {quote['rate_note']})*"
                if is_disc and quote.get("discount_idr") and quote.get("rate_note")
                else ""
            )
            quote["conversion_note"] = (
                f"Konversi otomatis dari budget **{format_rupiah(value)}** → **{format_robux_amount(robux_amount)} Robux**{disc_suffix}"
            )
        return quote

    return compute_deterministic_quote(method, value, has_server_tag=bool(has_server_tag))


def compute_exact_budget_quote(
    method: str,
    target_total_idr: int,
    has_server_tag: bool = False,
) -> dict:
    """
    Special case 'Uang Pas': customer wants to pay an exact total nominal on QRIS (e.g. Rp 45.000).
    Formula:
      1. admin_fee_idr = ceil(target_total_idr * admin_fee_rate)  (default 0.7%)
      2. net_idr = target_total_idr - admin_fee_idr
      3. robux_amount = ceil(net_idr * 1000 / unit_rate_per_1k)
      4. QRIS total = target_total_idr (subtotal = net_idr, admin fee = admin_fee_idr)
    """
    if method not in SELF_ORDER_METHODS:
        return {
            "ok": False,
            "error": "INVALID_METHOD",
            "message": "Metode tidak valid. Pilih: Via Commun / Group Payout, Via Send, atau Gamepass.",
        }

    target_total = int(target_total_idr or 0)
    if target_total <= 0:
        return {
            "ok": False,
            "error": "INVALID_BUDGET",
            "message": "Nominal uang pas harus lebih dari Rp 0 ya kak.",
        }

    rates = get_calc_rates()
    min_robux = get_calc_min_robux()
    unit_rate_per_1k = int(rates.get(method, CALC_RATES.get(method, 0)))
    if unit_rate_per_1k <= 0:
        return {
            "ok": False,
            "error": "INVALID_RATE",
            "message": "Rate metode belum dikonfigurasi oleh admin.",
        }

    fee_rate = get_admin_fee_rate()
    admin_fee_idr = int(math.ceil(target_total * fee_rate))
    net_idr = max(0, target_total - admin_fee_idr)
    robux_amount, _is_bulk = (
        convert_idr_to_robux_with_bulk_discount(
            net_idr,
            unit_rate_per_1k,
            round_up=True,
            has_server_tag=bool(has_server_tag),
        )
        if net_idr > 0
        else (0, False)
    )
    pricing = (
        calculate_bulk_discounted_subtotal(robux_amount, unit_rate_per_1k, has_server_tag=bool(has_server_tag))
        if robux_amount > 0
        else {
            "base_subtotal_idr": net_idr,
            "discount_percent": 0.0,
            "discount_idr": 0,
            "is_custom_rate": False,
            "rate_note": None,
        }
    )

    if robux_amount < min_robux:
        min_subtotal = int(math.ceil(min_robux * unit_rate_per_1k / 1000))
        min_idr_needed = int(calculate_qris_total_with_admin_fee(min_subtotal))
        return {
            "ok": False,
            "error": "BELOW_MINIMUM",
            "message": (
                f"Uang pas **{format_rupiah(target_total)}** (net {format_rupiah(net_idr)} setelah biaya admin QRIS) "
                f"baru dapat `{robux_amount} Robux` (minimal **{format_robux_amount(min_robux)} Robux** ≈ "
                f"**{format_rupiah(min_idr_needed)}** untuk {SELF_ORDER_METHOD_LABELS[method]})."
            ),
            "min_robux": min_robux,
        }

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
        "exact_budget": True,
        "method": method,
        "method_label": label,
        "robux_amount": robux_amount,
        "unit_rate": unit_rate_per_1k,
        "admin_fee_rate": fee_rate,
        "base_subtotal_idr": int(pricing["base_subtotal_idr"]),
        "discount_percent": float(pricing["discount_percent"]),
        "discount_idr": int(pricing["discount_idr"]),
        "is_custom_rate": bool(pricing["is_custom_rate"]),
        "rate_note": pricing["rate_note"],
        "subtotal_idr": net_idr,
        "admin_fee_idr": admin_fee_idr,
        "total_idr": target_total,
        "available_stock": available_stock,
        "stock_warning": stock_warning,
        "conversion_note": (
            f"Mode Uang Pas **{format_rupiah(target_total)}** "
            f"(net {format_rupiah(net_idr)} setelah biaya admin {format_rupiah(admin_fee_idr)}) "
            f"→ **{format_robux_amount(robux_amount)} Robux**"
        ),
    }


def compute_gamepass_price_with_tax(net_robux: int) -> int:
    """
    Roblox deducts 30% tax on Gamepass sales; MedusaBlox covers tax so customer receives
    exact net_robux by setting Gamepass price to ceil(net_robux / 0.7).
    """
    return int(math.ceil(max(1, int(net_robux)) / 0.7))


def get_missing_draft_slots(draft: Optional[dict]) -> list[str]:
    draft = draft or {}
    missing = []
    if not draft.get("robux_amount"):
        missing.append("robux_amount")
    if not draft.get("method"):
        missing.append("method")
    if not draft.get("roblox_username"):
        missing.append("roblox_username")
    if draft.get("method") == "gamepass" and not draft.get("gamepass_id"):
        missing.append("gamepass_id")
    return missing


async def check_username_commun_eligibility(session, username: str) -> dict:
    """
    Checks whether a Roblox username exists and is currently eligible for
    Via Commun / Group Payout across configured community groups.
    """
    clean_user = sanitize_roblox_username(username)
    if not clean_user:
        return {
            "checked": False,
            "exists": False,
            "eligible": False,
            "username": username,
            "eligible_groups": [],
            "pending_groups": [],
            "join_links": [],
            "summary": "Username Roblox tidak valid.",
        }

    if session is None or session.closed:
        return {
            "checked": False,
            "exists": True,
            "eligible": False,
            "username": clean_user,
            "eligible_groups": [],
            "pending_groups": [],
            "join_links": [],
            "summary": "HTTP session belum siap untuk cek eligibility.",
        }

    groups = get_configured_roblox_groups("community")
    if not groups:
        return {
            "checked": False,
            "exists": True,
            "eligible": True,
            "username": clean_user,
            "eligible_groups": [],
            "pending_groups": [],
            "join_links": [],
            "summary": "Daftar group community belum dikonfigurasi.",
        }

    try:
        user_obj = await lookup_roblox_user(session, clean_user)
        if not user_obj:
            return {
                "checked": True,
                "exists": False,
                "eligible": False,
                "username": clean_user,
                "eligible_groups": [],
                "pending_groups": [],
                "join_links": [
                    f"[{g.get('name') or 'Group ' + str(g['group_id'])}]({build_roblox_group_share_url(str(g['group_id']))})"
                    for g in groups[:3]
                ],
                "summary": f"Username Roblox `{clean_user}` tidak ditemukan.",
            }

        user_id = int(user_obj["id"])
        resolved_name = str(user_obj.get("name") or clean_user)
        now_utc = datetime.now(timezone.utc)
        eligible_groups: list[str] = []
        pending_groups: list[str] = []
        join_links: list[str] = []

        for grp in groups[:6]:
            gid = str(grp["group_id"])
            min_days = int(grp.get("min_days", 3))
            g_name = grp.get("name") or f"Group {gid}"
            join_links.append(f"[{g_name}]({build_roblox_group_share_url(gid)})")

            membership = await get_group_membership(session, gid, user_id)
            if not membership:
                continue
            create_time_str = membership.get("createTime")
            if not create_time_str:
                continue
            joined_dt = datetime.fromisoformat(create_time_str.replace("Z", "+00:00"))
            available_at = joined_dt + timedelta(days=min_days)
            if now_utc >= available_at:
                eligible_groups.append(g_name)
            else:
                pending_groups.append(f"{g_name} ({format_remaining_time(available_at, now_utc)})")

        is_eligible = len(eligible_groups) > 0
        if is_eligible:
            summary = f"Akun `{resolved_name}` eligible Via Commun ({', '.join(eligible_groups)})."
        elif pending_groups:
            summary = f"Akun `{resolved_name}` belum melewati minimal hari join group: {', '.join(pending_groups)}."
        else:
            summary = f"Akun `{resolved_name}` belum join group community MedusaBlox."

        return {
            "checked": True,
            "exists": True,
            "eligible": is_eligible,
            "username": resolved_name,
            "user_id": user_id,
            "eligible_groups": eligible_groups,
            "pending_groups": pending_groups,
            "join_links": join_links[:3],
            "summary": summary,
        }
    except Exception as e:
        return {
            "checked": False,
            "exists": True,
            "eligible": False,
            "username": clean_user,
            "eligible_groups": [],
            "pending_groups": [],
            "join_links": [],
            "summary": f"Gagal cek eligibility Roblox sementara: {e}",
        }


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


def _format_discount_label(discount_percent: Optional[float], rate_note: Optional[str]) -> str:
    pct_str = format_discount_percent(float(discount_percent or 0))
    note_lower = str(rate_note or "").lower()
    if "bulk" in note_lower and "tag" in note_lower:
        return f"🎉 Diskon Bulk + Tag Anak Medusa ({pct_str}%)"
    if "tag" in note_lower:
        return f"🏷️ Diskon Tag Anak Medusa ({pct_str}%)"
    return f"🎉 Diskon Bulk Discord ({pct_str}%)"


def format_price_breakdown_lines(
    subtotal_idr: int,
    admin_fee_idr: int,
    total_idr: int,
    base_subtotal_idr: Optional[int] = None,
    discount_percent: Optional[float] = None,
    discount_idr: Optional[int] = None,
    total_label: str = "Total Bayar",
    rate_note: Optional[str] = None,
) -> str:
    disc_amt = int(discount_idr or 0)
    base_sub = int(base_subtotal_idr or 0)
    lines: list[str] = []
    if disc_amt > 0 and base_sub > int(subtotal_idr or 0):
        disc_label = _format_discount_label(discount_percent, rate_note)
        lines.append(f"Harga Normal: ~~{format_rupiah(base_sub)}~~")
        lines.append(f"{disc_label}: **-{format_rupiah(disc_amt)}**")
        lines.append(f"Subtotal Setelah Diskon: {format_rupiah(int(subtotal_idr or 0))}")
    else:
        lines.append(f"Subtotal: {format_rupiah(int(subtotal_idr or 0))}")
    lines.append(f"Biaya Admin QRIS: {format_rupiah(int(admin_fee_idr or 0))}")
    lines.append(f"**{total_label}: {format_rupiah(int(total_idr or 0))}**")
    return "\n".join(lines)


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
        order_val = format_copy_codeblock(draft["order_number"])
        if draft.get("order_url"):
            order_val += f"[Buka di Web]({draft['order_url']})"
        embed.add_field(name="Order Number", value=order_val, inline=True)
    embed.add_field(
        name="Username Roblox",
        value=format_copy_codeblock(draft.get("roblox_username"), fallback="Belum diisi"),
        inline=True,
    )
    embed.add_field(name="Metode", value=f"**{method_label}**", inline=True)
    embed.add_field(
        name="Jumlah Robux",
        value=f"**{format_robux_amount(int(robux))} Robux**" if robux else "Belum diisi",
        inline=True,
    )
    if method == "gamepass" and robux:
        gp_price = compute_gamepass_price_with_tax(int(robux))
        gp_id = draft.get("gamepass_id")
        gp_val = (
            f"[`{gp_id}`](https://www.roblox.com/game-pass/{gp_id})"
            if gp_id
            else f"⚠️ Belum diisi — buat Gamepass seharga **{format_robux_amount(gp_price)} Robux** lalu kirim link/ID-nya!"
        )
        embed.add_field(
            name="🎮 Info Gamepass (Pajak 30% Ditanggung Medusa)",
            value=(
                f"Set Harga Gamepass: **{format_robux_amount(gp_price)} Robux** *(terima bersih {format_robux_amount(int(robux))} Robux)*\n"
                f"Gamepass ID / Link: {gp_val}"
            ),
            inline=False,
        )
    if total_idr:
        price_val = format_price_breakdown_lines(
            subtotal_idr=int(subtotal_idr or 0),
            admin_fee_idr=int(admin_fee_idr or 0),
            total_idr=int(total_idr),
            base_subtotal_idr=draft.get("base_subtotal_idr"),
            discount_percent=draft.get("discount_percent"),
            discount_idr=draft.get("discount_idr"),
            total_label="Total Bayar (QRIS)",
            rate_note=draft.get("rate_note"),
        )
        if is_bank_transfer_eligible(int(subtotal_idr or 0)):
            price_val += (
                f"\n🏦 *Transaksi ≥ Rp 1.000.000 bisa bayar via **Transfer Bank (BCA / BRI / SeaBank)**: "
                f"**{format_rupiah(int(subtotal_idr or 0))}** (tanpa biaya admin QRIS 0,7%)!*"
            )
        embed.add_field(
            name="Rincian Harga",
            value=price_val,
            inline=False,
        )
    if draft.get("payment_proof_url"):
        embed.add_field(name="Bukti Pembayaran", value=f"[Lihat Lampiran]({draft['payment_proof_url']})", inline=False)
    if extra_note:
        embed.add_field(name="Next Step", value=extra_note[:1000], inline=False)
    return embed


async def _delete_message_safely(channel: discord.TextChannel, message_id: Optional[str]) -> bool:
    if not message_id or not str(message_id).strip().isdigit():
        return False
    try:
        msg = await channel.fetch_message(int(str(message_id).strip()))
        await msg.delete()
        return True
    except discord.NotFound:
        return True
    except Exception:
        return False


async def cleanup_superseded_order_messages(
    channel: discord.TextChannel,
    draft: dict,
    new_rev: int,
    *,
    delete_qris: bool = True,
    delete_choice: bool = True,
    delete_revision: bool = False,
    strip_welcome_summary: bool = False,
) -> None:
    """
    Keeps ticket channels clean on order revision / payment method switch by deleting
    outdated QRIS, payment-choice, and previous revision messages instead of piling them up.
    Falls back to editing '[BATAL]' only if Discord blocks deletion.
    """
    if delete_qris:
        prev_qris_id = draft.get("qris_message_id")
        if prev_qris_id and str(prev_qris_id).strip().isdigit():
            deleted = await _delete_message_safely(channel, prev_qris_id)
            if not deleted and draft.get("qris_status") == "ACTIVE":
                try:
                    old_msg = await channel.fetch_message(int(prev_qris_id))
                    notice = f"⚠️ **[PEMBAYARAN LAMA DIBATALKAN — Diganti Revisi #{new_rev}]** Jangan transfer pakai instruksi ini ya kak!"
                    old_embed = old_msg.embeds[0] if old_msg.embeds else None
                    if old_embed:
                        old_embed.color = discord.Color.red()
                        old_embed.title = f"❌ [BATAL] {old_embed.title or 'Instruksi Pembayaran'}"
                        await old_msg.edit(content=notice, embed=old_embed, view=None)
                    else:
                        await old_msg.edit(content=notice, view=None)
                except Exception:
                    pass

    if delete_choice:
        await _delete_message_safely(channel, draft.get("payment_choice_message_id"))

    if delete_revision:
        await _delete_message_safely(channel, draft.get("revision_message_id"))

    if strip_welcome_summary:
        welcome_id = draft.get("welcome_message_id")
        if welcome_id and str(welcome_id).strip().isdigit():
            try:
                welcome_msg = await channel.fetch_message(int(str(welcome_id).strip()))
                if welcome_msg.embeds and len(welcome_msg.embeds) > 1:
                    # Keep Welcome card + control buttons intact, strip the outdated 2nd order summary embed
                    await welcome_msg.edit(embeds=[welcome_msg.embeds[0]])
            except Exception:
                pass


async def supersede_previous_qris_message(channel: discord.TextChannel, draft: dict, new_rev: int) -> None:
    await cleanup_superseded_order_messages(
        channel,
        draft,
        new_rev,
        delete_qris=True,
        delete_choice=True,
        delete_revision=False,
        strip_welcome_summary=False,
    )


async def issue_qris_for_ticket_draft(
    channel: discord.TextChannel,
    guild: discord.Guild,
    draft: dict,
    region: str = "indonesia",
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
    norm_region = "luar_negeri" if str(region or "").strip().lower() in ("luar_negeri", "foreign", "foreigner", "qris_foreign", "qris_luar_negeri", "international") else "indonesia"
    has_foreigner = bool(gcfg.get("foreigner_static_qris"))

    if norm_region == "luar_negeri":
        static_qris = gcfg.get("foreigner_static_qris")
        if not static_qris:
            return {
                "ok": False,
                "error": "FOREIGNER_QRIS_NOT_CONFIGURED",
                "message": "QRIS Luar Negeri (Foreigner) belum dikonfigurasi di server ini. Silakan pilih **🇮🇩 QRIS Indonesia** ya kak.",
            }
        region_badge = "🌐 Luar Negeri"
        stored_pay_method = "qris_foreign"
    else:
        static_qris = gcfg.get("static_qris")
        if not static_qris:
            return {
                "ok": False,
                "error": "QRIS_NOT_CONFIGURED",
                "message": "QRIS server belum disetup admin nih. Klik Panggil Admin ya kak.",
            }
        region_badge = "🇮🇩 Indonesia"
        stored_pay_method = "qris_id"

    merchant_name = (
        gcfg.get("merchant_name")
        or parse_merchant_name_from_qris_payload(static_qris)
        or "MedusaBlox"
    )

    try:
        dynamic_payload = make_dynamic_qris(static_qris, total_idr)
    except ValueError:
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
    filename = f"qris_{norm_region}_rev{rev_no}_{total_idr}.png"
    file = discord.File(qr_buf, filename=filename)

    method_label = SELF_ORDER_METHOD_LABELS.get(draft.get("method"), draft.get("method") or "-")
    order_number = draft.get("order_number")
    order_line = f"Order Number: `{order_number}`\n" if order_number else ""
    gp_line = ""
    if draft.get("method") == "gamepass" and draft.get("gamepass_id"):
        gp_id = draft["gamepass_id"]
        gp_price = compute_gamepass_price_with_tax(int(draft.get("robux_amount") or 0))
        gp_line = f"Gamepass: [`{gp_id}`](https://www.roblox.com/game-pass/{gp_id}) *(Set harga {format_robux_amount(gp_price)} Robux)*\n"
    price_block = format_price_breakdown_lines(
        subtotal_idr=subtotal_idr,
        admin_fee_idr=int(draft.get("admin_fee_idr") or 0),
        total_idr=total_idr,
        base_subtotal_idr=draft.get("base_subtotal_idr"),
        discount_percent=draft.get("discount_percent"),
        discount_idr=draft.get("discount_idr"),
        total_label="Total Transfer",
        rate_note=draft.get("rate_note"),
    )
    embed = discord.Embed(
        title=f"💳 QRIS Pembayaran ({region_badge}) — Revisi #{rev_no}",
        description=(
            f"**{format_robux_amount(int(draft.get('robux_amount') or 0))} Robux** (`{method_label}`) • **{region_badge}**\n"
            f"{gp_line}\n"
            f"{price_block}\n\n"
            "Udah beres transfer? Langsung klik **📸 Upload Bukti Bayar** di bawah ya kak! 🔥\n"
            "*Mau ganti QRIS region lain / ubah nominal sebelum transfer? Pakai tombol di bawah, QRIS ini bakal otomatis kebatalin.*"
        ),
        color=0x1A1F5E,
        timestamp=datetime.now(timezone.utc),
    )
    if order_number:
        embed.add_field(name="Order Number", value=format_copy_codeblock(order_number), inline=True)
    embed.add_field(name="Username Roblox", value=format_copy_codeblock(draft.get("roblox_username")), inline=True)
    embed.set_image(url=f"attachment://{filename}")
    embed.set_footer(
        text=f"Merchant: {merchant_name} • {region_badge} • Revisi #{rev_no}" + (f" • {order_number}" if order_number else "")
    )

    from .views import build_ticket_qris_action_view

    qris_view = build_ticket_qris_action_view(
        region=norm_region,
        has_foreigner=True,
        allow_bank=is_bank_transfer_eligible(subtotal_idr),
    )
    sent_msg = await channel.send(embed=embed, file=file, view=qris_view)
    store = get_ticket_store()
    updated_draft = await store.upsert_draft(
        channel.id,
        qris_message_id=str(sent_msg.id),
        payment_choice_message_id=None,
        qris_status="ACTIVE",
        payment_method=stored_pay_method,
    )
    await store.update_ticket(channel.id, status="AWAITING_PAYMENT")
    return {
        "ok": True,
        "payment_method": stored_pay_method,
        "qris_region": norm_region,
        "region_badge": region_badge,
        "revision_no": rev_no,
        "total_idr": total_idr,
        "order_number": order_number,
        "qris_message_id": str(sent_msg.id),
        "draft": updated_draft,
    }


async def issue_bank_transfer_for_ticket_draft(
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
    if subtotal_idr <= 0:
        return {
            "ok": False,
            "error": "INCOMPLETE_DRAFT",
            "message": "Nominal order belum lengkap. Klik Ubah Order dulu ya kak.",
        }

    if not is_bank_transfer_eligible(subtotal_idr):
        return {
            "ok": False,
            "error": "BANK_TRANSFER_BELOW_MINIMUM",
            "message": "Pembayaran Transfer Bank hanya tersedia untuk transaksi minimal **Rp 1.000.000** ya kak. Gunakan QRIS untuk transaksi ini.",
        }

    rev_no = max(1, int(draft.get("revision_no") or 1))
    await supersede_previous_qris_message(channel, draft, rev_no)

    method_label = SELF_ORDER_METHOD_LABELS.get(draft.get("method"), draft.get("method") or "-")
    order_number = draft.get("order_number")
    order_line = f"Order Number: `{order_number}`\n" if order_number else ""
    gp_line = ""
    if draft.get("method") == "gamepass" and draft.get("gamepass_id"):
        gp_id = draft["gamepass_id"]
        gp_price = compute_gamepass_price_with_tax(int(draft.get("robux_amount") or 0))
        gp_line = f"Gamepass: [`{gp_id}`](https://www.roblox.com/game-pass/{gp_id}) *(Set harga {format_robux_amount(gp_price)} Robux)*\n"

    disc_amt = int(draft.get("discount_idr") or 0)
    base_sub = int(draft.get("base_subtotal_idr") or 0)
    price_lines: list[str] = []
    if disc_amt > 0 and base_sub > subtotal_idr:
        disc_label = _format_discount_label(draft.get("discount_percent"), draft.get("rate_note"))
        price_lines.append(f"Harga Normal: ~~{format_rupiah(base_sub)}~~")
        price_lines.append(f"{disc_label}: **-{format_rupiah(disc_amt)}**")
    price_lines.append("Biaya Admin: **Rp 0** *(Tanpa biaya admin QRIS 0,7%; biaya transfer antarbank ditanggung pengirim)*")
    price_lines.append(f"**Total Transfer: {format_rupiah(subtotal_idr)}**")

    embed = discord.Embed(
        title=f"🏦 Transfer Bank — Revisi #{rev_no}",
        description=(
            f"**{format_robux_amount(int(draft.get('robux_amount') or 0))} Robux** (`{method_label}`)\n"
            f"{gp_line}\n"
            + "\n".join(price_lines)
            + "\n\n**Rekening Tujuan (Tap ikon salin di kanan atas kotak):**\n"
            + format_bank_transfer_accounts_block()
            + "\n\nUdah beres transfer? Langsung klik **📸 Upload Bukti Bayar** di bawah ya kak! 🔥\n"
            "*Mau ganti ke QRIS atau ubah nominal sebelum transfer? Pakai tombol di bawah ya.*"
        ),
        color=0x0EA5E9,
        timestamp=datetime.now(timezone.utc),
    )
    if order_number:
        embed.add_field(name="Order Number", value=format_copy_codeblock(order_number), inline=True)
    embed.add_field(name="Username Roblox", value=format_copy_codeblock(draft.get("roblox_username")), inline=True)
    embed.add_field(name="Nominal Transfer", value=format_copy_codeblock(subtotal_idr), inline=True)
    embed.set_footer(
        text=f"Transfer Bank (BCA / BRI / SeaBank) • Revisi #{rev_no}" + (f" • {order_number}" if order_number else "")
    )

    from .views import build_ticket_bank_action_view

    sent_msg = await channel.send(embed=embed, view=build_ticket_bank_action_view(has_foreigner=True))
    store = get_ticket_store()
    updated_draft = await store.upsert_draft(
        channel.id,
        qris_message_id=str(sent_msg.id),
        payment_choice_message_id=None,
        qris_status="ACTIVE",
        payment_method="bank",
    )
    await store.update_ticket(channel.id, status="AWAITING_PAYMENT")
    return {
        "ok": True,
        "payment_method": "bank",
        "revision_no": rev_no,
        "total_idr": subtotal_idr,
        "order_number": order_number,
        "qris_message_id": str(sent_msg.id),
        "draft": updated_draft,
    }


async def send_payment_method_choice_for_ticket_draft(
    channel: discord.TextChannel,
    guild: discord.Guild,
    draft: dict,
) -> dict:
    rev_no = max(1, int(draft.get("revision_no") or 1))
    subtotal_idr = int(draft.get("subtotal_idr") or 0)
    total_qris_idr = int(draft.get("total_idr") or 0)
    admin_fee_idr = int(draft.get("admin_fee_idr") or 0)
    order_number = draft.get("order_number")
    order_line = f"Order Number: `{order_number}`\n" if order_number else ""
    method_label = SELF_ORDER_METHOD_LABELS.get(draft.get("method"), draft.get("method") or "-")

    allow_bank = is_bank_transfer_eligible(subtotal_idr)

    option_lines = [
        f"• **🇮🇩 QRIS Indonesia** — **{format_rupiah(total_qris_idr)}** *(termasuk biaya admin QRIS {format_rupiah(admin_fee_idr)})*",
        f"• **🌐 QRIS Luar Negeri (Cross-Border)** — **{format_rupiah(total_qris_idr)}** *(termasuk biaya admin QRIS {format_rupiah(admin_fee_idr)})*",
    ]
    if allow_bank:
        option_lines.append(
            f"• **🏦 Transfer Bank (BCA / BRI / SeaBank)** — **{format_rupiah(subtotal_idr)}** *(Khusus ≥ Rp 1.000.000, tanpa biaya admin QRIS 0,7%)*"
        )

    embed = discord.Embed(
        title=f"💳 Pilih Metode Pembayaran — Revisi #{rev_no}",
        description=(
            f"{order_line}"
            f"**{format_robux_amount(int(draft.get('robux_amount') or 0))} Robux** (`{method_label}`) • "
            f"Roblox: `{draft.get('roblox_username') or '-'}`\n\n"
            "Silakan pilih metode / region pembayaran di bawah:\n"
            + "\n".join(option_lines)
            + "\n\nKlik tombol pilihan kamu di bawah ya kak! 👇"
        ),
        color=0x2ECC71,
        timestamp=datetime.now(timezone.utc),
    )

    from .views import build_ticket_payment_choice_view

    await cleanup_superseded_order_messages(
        channel,
        draft,
        rev_no,
        delete_qris=True,
        delete_choice=True,
        delete_revision=False,
        strip_welcome_summary=False,
    )
    sent_choice = await channel.send(
        embed=embed,
        view=build_ticket_payment_choice_view(has_foreigner=True, allow_bank=allow_bank),
    )
    await get_ticket_store().upsert_draft(
        channel.id,
        payment_choice_message_id=str(sent_choice.id),
        qris_message_id=None,
        qris_status="NONE",
    )
    return {
        "ok": True,
        "awaiting_payment_method": True,
        "revision_no": rev_no,
        "subtotal_idr": subtotal_idr,
        "total_idr": total_qris_idr,
        "order_number": order_number,
        "message": (
            f"Order `{order_number}` siap! Silakan pilih **🇮🇩 QRIS Indonesia** / **🌐 QRIS Luar Negeri**"
            + (" / **🏦 Transfer Bank**" if allow_bank else "")
            + " pada tombol di bawah."
            if order_number
            else "Silakan pilih **🇮🇩 QRIS Indonesia** / **🌐 QRIS Luar Negeri** pada tombol di bawah."
        ),
    }


async def confirm_and_create_ticket_order(
    bot,
    channel: discord.TextChannel,
    guild: discord.Guild,
    payment_method: Optional[str] = None,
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
        if missing == ["gamepass_id"] and draft.get("robux_amount"):
            gp_price = compute_gamepass_price_with_tax(int(draft["robux_amount"]))
            return {
                "ok": False,
                "error": "MISSING_GAMEPASS_ID",
                "missing_slots": missing,
                "gamepass_price_to_set": gp_price,
                "message": (
                    f"Link/ID Gamepass belum diisi nih kak! Buat Gamepass seharga **{format_robux_amount(gp_price)} Robux** "
                    f"(pajak 30% ditanggung Medusa biar terima bersih {format_robux_amount(int(draft['robux_amount']))} Robux), "
                    "terus paste link/ID Gamepass-nya di chat atau lewat tombol **✏️ Ubah Order** ya."
                ),
            }
        return {
            "ok": False,
            "error": "MISSING_SLOTS",
            "missing_slots": missing,
            "message": f"Data pesanan belum lengkap: {', '.join(missing)}.",
        }

    if not draft.get("total_idr"):
        quote = compute_deterministic_quote(
            str(draft["method"]),
            int(draft["robux_amount"]),
            has_server_tag=bool(draft.get("has_server_tag")),
        )
        if not quote.get("ok"):
            return quote
        draft = await store.upsert_draft(
            channel.id,
            revision_no=max(1, int(draft.get("revision_no") or 1)),
            unit_rate=quote["unit_rate"],
            base_subtotal_idr=quote["base_subtotal_idr"],
            discount_percent=quote["discount_percent"],
            discount_idr=quote["discount_idr"],
            rate_note=quote["rate_note"],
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
                gamepass_id=draft.get("gamepass_id") if draft.get("method") == "gamepass" else None,
                has_server_tag=bool(draft.get("has_server_tag")),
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

    subtotal_idr = int(draft.get("subtotal_idr") or 0)
    bank_eligible = is_bank_transfer_eligible(subtotal_idr)
    gcfg = get_guild_config(guild.id) or {}
    has_foreigner = bool(gcfg.get("foreigner_static_qris"))

    norm_pay = str(payment_method or "").strip().lower() or None
    if norm_pay in ("transfer", "transfer_bank", "bank_transfer", "bca", "bri", "seabank"):
        norm_pay = "bank"
    elif norm_pay in ("qris_foreign", "qris_luar_negeri", "luar_negeri", "foreign", "foreigner", "international", "ln"):
        norm_pay = "qris_foreign"
    elif norm_pay in ("qris", "qris_id", "qris_indonesia", "indonesia", "indo", "lokal"):
        norm_pay = "qris_id"

    if norm_pay == "bank":
        pay_res = await issue_bank_transfer_for_ticket_draft(channel, guild, draft)
        if not pay_res.get("ok"):
            return pay_res
        return {
            "ok": True,
            "payment_method": "bank",
            "order_number": order_number,
            "order_url": order_url,
            "order_warning": order_warning,
            "revision_no": pay_res["revision_no"],
            "total_idr": pay_res["total_idr"],
            "message": (
                f"Gas! Order `{order_number}` & instruksi **Transfer Bank** Revisi #{pay_res['revision_no']} "
                f"({format_rupiah(int(pay_res['total_idr']))}) udah siap di bawah."
                if order_number
                else f"Gas! Instruksi **Transfer Bank** Revisi #{pay_res['revision_no']} ({format_rupiah(int(pay_res['total_idr']))}) udah siap di bawah."
            ),
        }

    if norm_pay is None:
        choice_res = await send_payment_method_choice_for_ticket_draft(channel, guild, draft)
        choice_res["order_url"] = order_url
        choice_res["order_warning"] = order_warning
        return choice_res

    target_region = "luar_negeri" if norm_pay == "qris_foreign" else "indonesia"
    qris_res = await issue_qris_for_ticket_draft(channel, guild, draft, region=target_region)
    if not qris_res.get("ok"):
        return qris_res

    region_badge = qris_res.get("region_badge", "🇮🇩 Indonesia")
    return {
        "ok": True,
        "payment_method": qris_res["payment_method"],
        "qris_region": qris_res["qris_region"],
        "order_number": order_number,
        "order_url": order_url,
        "order_warning": order_warning,
        "revision_no": qris_res["revision_no"],
        "total_idr": qris_res["total_idr"],
        "message": (
            f"Gas! Order `{order_number}` & QRIS ({region_badge}) Revisi #{qris_res['revision_no']} "
            f"({format_rupiah(int(qris_res['total_idr']))}) udah siap di bawah."
            if order_number
            else f"Gas! QRIS ({region_badge}) Revisi #{qris_res['revision_no']} ({format_rupiah(int(qris_res['total_idr']))}) udah siap di bawah."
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
    initial_gamepass_id: Optional[str] = None,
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

    ticket = await store.create_ticket(channel.id, guild.id, member.id, str(member), ticket_type="order")

    clean_rblx = sanitize_roblox_username(initial_username) or initial_username
    # Revision #1 & #2: Default check eligibility for Via Commun on ticket creation
    elig = await check_username_commun_eligibility(getattr(bot, "http_session", None), clean_rblx)
    resolved_rblx = elig.get("username") or clean_rblx
    if elig.get("checked"):
        elig_status = "ELIGIBLE" if elig.get("eligible") else "NOT_ELIGIBLE"
    else:
        elig_status = "UNKNOWN"

    has_tag_result, _ = await sync_member_server_tag_role(bot, member, force_rest=True, source="ticket_open")
    has_server_tag = bool(has_tag_result)

    quote = compute_deterministic_quote(initial_method, int(initial_robux), has_server_tag=has_server_tag)
    draft_updates = {
        "revision_no": 1,
        "roblox_username": resolved_rblx,
        "method": initial_method,
        "robux_amount": int(initial_robux),
        "has_server_tag": 1 if has_server_tag else 0,
        "gamepass_id": initial_gamepass_id if initial_method == "gamepass" else None,
        "eligibility_status": elig_status,
        "eligibility_note": elig.get("summary"),
    }
    quote_warning = None
    if quote.get("ok"):
        draft_updates.update(
            {
                "unit_rate": quote["unit_rate"],
                "base_subtotal_idr": quote["base_subtotal_idr"],
                "discount_percent": quote["discount_percent"],
                "discount_idr": quote["discount_idr"],
                "rate_note": quote["rate_note"],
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

    from .views import TicketControlView, TicketEligibilityFallbackView

    welcome_text = cfg.get("welcome_message") or (
        "Yo kak! 👋 Welcome di ticket self-order MedusaBlox. Cek detail pesanan kamu di bawah ya—"
        "kalau udah pas tinggal klik **Konfirmasi & Buat Order**, scan QRIS, terus upload bukti TF. Sat-set anti ribet! ⚡"
    )
    embed = discord.Embed(
        title="🎫 Order Ticket — MedusaBlox",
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

    role_mentions = " ".join(r.mention for r in support_roles)
    mention_line = f"{member.mention}" + (f" {role_mentions}" if role_mentions else "")

    # Revision #2: Not eligible for Via Commun -> inform only Via Username (Via Send) is available & ask confirmation
    if initial_method == "group" and elig_status == "NOT_ELIGIBLE":
        send_quote = compute_deterministic_quote("send", int(initial_robux), has_server_tag=has_server_tag)
        join_links = elig.get("join_links") or []
        join_text = (" • ".join(join_links)) if join_links else ""

        fallback_embed = discord.Embed(
            title="⚠️ Akun Belum Eligible Via Commun",
            description=(
                f"{elig.get('summary')}\n\n"
                f"Karena akun `{resolved_rblx}` belum eligible untuk **Via Commun / Group Payout**, "
                "saat ini kamu **hanya bisa top up Via Username (`Via Send`)** ya kak! ✈️"
                + (f"\n*(Untuk order berikutnya bisa join group dulu di sini: {join_text})*" if join_text else "")
            ),
            color=0xF59E0B,
            timestamp=datetime.now(timezone.utc),
        )
        fallback_embed.add_field(name="Username Roblox", value=f"`{resolved_rblx}`", inline=True)
        fallback_embed.add_field(name="Jumlah Robux", value=f"**{format_robux_amount(int(initial_robux))} Robux**", inline=True)
        fallback_embed.add_field(name="Metode Tersedia", value="**Via Send (Via Username)**", inline=True)
        if send_quote.get("ok"):
            fallback_embed.add_field(
                name="Estimasi Harga Via Username (Via Send)",
                value=format_price_breakdown_lines(
                    subtotal_idr=send_quote["subtotal_idr"],
                    admin_fee_idr=send_quote["admin_fee_idr"],
                    total_idr=send_quote["total_idr"],
                    base_subtotal_idr=send_quote.get("base_subtotal_idr"),
                    discount_percent=send_quote.get("discount_percent"),
                    discount_idr=send_quote.get("discount_idr"),
                    total_label="Total Bayar",
                    rate_note=send_quote.get("rate_note"),
                ),
                inline=False,
            )
        if conversion_note:
            fallback_embed.add_field(name="Konversi Budget", value=conversion_note, inline=False)
        fallback_embed.add_field(
            name="Konfirmasi Lanjut",
            value=(
                "Mau lanjut top up **Via Username (`Via Send`)** dengan total di atas?\n"
                "• Klik **✅ Lanjut Via Username (Send)** di bawah (atau balas `lanjut` di chat) untuk langsung buat order & QRIS.\n"
                "• Mau ganti nominal / username? Klik **✏️ Ubah Order**."
            ),
            inline=False,
        )

        welcome_msg = await channel.send(
            content=mention_line,
            embeds=[embed, fallback_embed],
            view=TicketEligibilityFallbackView(),
        )
        await store.upsert_draft(channel.id, welcome_message_id=str(welcome_msg.id))
        return channel, f"Ticket siap di {channel.mention} — cek info eligibility Via Commun & konfirmasi Via Username ya kak!"

    note_parts = []
    if elig_status == "ELIGIBLE":
        note_parts.append(f"✅ {elig.get('summary')}")
    elif elig_status == "NOT_ELIGIBLE":
        note_parts.append(f"ℹ️ Info Via Commun: {elig.get('summary')}")
    if conversion_note:
        note_parts.append(f"💱 {conversion_note}")
    if quote_warning:
        note_parts.append(f"⚠️ {quote_warning}")
    if initial_method == "gamepass" and not initial_gamepass_id:
        gp_price = compute_gamepass_price_with_tax(int(initial_robux))
        note_parts.append(
            f"🎮 **Langkah Gamepass:** Buat Gamepass seharga **{format_robux_amount(gp_price)} Robux** "
            f"(pajak 30% ditanggung Medusa, kamu terima bersih {format_robux_amount(int(initial_robux))} Robux), "
            "lalu paste link/ID Gamepass di chat atau lewat **✏️ Ubah Order** sebelum klik Konfirmasi!"
        )
    else:
        note_parts.append(
            "• Udah bener semua? Langsung klik **✅ Konfirmasi & Buat Order** (atau ketik `benar` di chat) buat dapet QRIS!"
        )
    note_parts.append("• Salah nominal / mau ganti metode? Klik **✏️ Ubah Order** atau tulis di chat.")
    note_parts.append("• Butuh bantuan langsung? Klik **🙋 Panggil Admin**.")

    summary_embed = build_draft_summary_embed(
        ticket,
        draft,
        title="🧾 Cek Detail Pesanan Kamu",
        color=0x2ECC71,
        extra_note="\n".join(note_parts),
    )

    welcome_msg = await channel.send(content=mention_line, embeds=[embed, summary_embed], view=TicketControlView())
    await store.upsert_draft(channel.id, welcome_message_id=str(welcome_msg.id))

    return channel, f"Ticket kamu udah siap di {channel.mention} — yuk langsung konfirmasi! ⚡"


async def create_support_ticket_channel(
    bot,
    guild: discord.Guild,
    member: discord.Member,
    topic: str,
    question: str,
) -> tuple[Optional[discord.TextChannel], str]:
    """
    Creates a Support / Limited Item Inquiry ticket channel (Revision #3).
    """
    store = get_ticket_store()
    cfg = get_ticket_ai_config(guild.id)

    max_open = int(cfg.get("max_open_tickets_per_user") or 2)
    open_count = await store.count_open_tickets_for_user(guild.id, member.id)
    if open_count >= max_open:
        return None, f"Kamu masih punya {open_count} ticket aktif nih (maks {max_open}). Tutup ticket sebelumnya dulu ya kak!"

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
    clean_name = re.sub(r"[^a-z0-9]+", "-", (member.name or "user").lower()).strip("-")[:16] or "user"
    ch_name = f"support-{clean_name}-{suffix}"
    try:
        channel = await guild.create_text_channel(
            name=ch_name,
            category=category,
            overwrites=overwrites,
            topic=f"MedusaBlox Support ({topic}) • User: {member} ({member.id})",
            reason=f"Support ticket dibuka oleh {member}",
        )
    except discord.Forbidden:
        return None, "Bot tidak punya izin `Manage Channels` untuk membuat channel support."
    except Exception as e:
        return None, f"Gagal membuat channel support: {e}"

    await store.create_ticket(channel.id, guild.id, member.id, str(member), ticket_type="support")

    topic_labels = {
        "limited_item": "👑 Tanya Stok / Beli Limited Item",
        "robux_info": "💎 Tanya Top Up Robux / Eligibility",
        "other": "🛠️ Kendala Order / Lainnya",
    }
    topic_label = topic_labels.get(topic, topic)

    from .views import SupportTicketControlView

    embed = discord.Embed(
        title="💬 Support Ticket — MedusaBlox",
        description=(
            "Yo kak! 👋 Welcome di Support Ticket MedusaBlox. "
            "Kamu bisa langsung chat santai di sini—mau tanya **Limited Item yang lagi in-stock**, "
            "cek eligibility, atau ada kendala order, tim Support & AI CS siap bantu! ⚡"
        ),
        color=0x3B82F6,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="Topik", value=topic_label, inline=True)
    embed.add_field(
        name="Jam Admin",
        value=f"`{cfg.get('work_hours_start', '05:00')}–{cfg.get('work_hours_end', '22:00')} WIB`",
        inline=True,
    )
    if question:
        embed.add_field(name="Pertanyaan Awal", value=question[:900], inline=False)

    role_mentions = " ".join(r.mention for r in support_roles)
    mention_line = f"{member.mention}" + (f" {role_mentions}" if role_mentions else "")
    await channel.send(content=mention_line, embed=embed, view=SupportTicketControlView())

    if question:
        full_q = f"[Topik: {topic_label}] {question}"
        await store.append_message(channel.id, "user", full_q, author_name=str(member))
        from ..ai.agent import trigger_ai_reply_for_support_opening

        await trigger_ai_reply_for_support_opening(bot, channel, full_q)

    return channel, f"Support ticket kamu udah siap di {channel.mention}! 💬"


CHAT_PROOF_CONFIRM_PREFIX = "medusa:ticket:confirm_chat_proof:"
CHAT_PROOF_IGNORE_PREFIX = "medusa:ticket:ignore_chat_proof:"


async def maybe_prompt_chat_image_as_proof(
    message: discord.Message,
    ticket: dict,
) -> bool:
    """
    Safeguard against non-payment screenshots (e.g. Roblox item / gamepass / profile pics)
    being blindly treated as payment proof:
    - Never auto-locks or marks an order PAID from raw chat images.
    - Only when status == AWAITING_PAYMENT with an active unlocked payment instruction,
      asks the customer to explicitly confirm via button whether the photo is payment proof.
    """
    if ticket.get("ticket_type", "order") != "order":
        return False
    if ticket.get("status") != "AWAITING_PAYMENT":
        return False

    store = get_ticket_store()
    draft = await store.get_draft(message.channel.id) or {}
    if int(draft.get("is_locked") or 0) == 1:
        return False
    if draft.get("qris_status") != "ACTIVE":
        return False

    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="Ya, Ini Bukti Bayar",
            emoji="✅",
            style=discord.ButtonStyle.success,
            custom_id=f"{CHAT_PROOF_CONFIRM_PREFIX}{message.id}",
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Bukan Bukti Bayar",
            emoji="❌",
            style=discord.ButtonStyle.secondary,
            custom_id=f"{CHAT_PROOF_IGNORE_PREFIX}{message.id}",
        )
    )
    view.stop()

    try:
        await message.reply(
            content=(
                "📸 Apakah gambar di atas **bukti pembayaran** untuk pesanan kamu?\n"
                "• Kalau **iya**, klik **✅ Ya, Ini Bukti Bayar** di bawah.\n"
                "• Kalau **bukan** (misal screenshot item/gamepass/akun), klik **❌ Bukan Bukti Bayar** atau abaikan aja ya kak!"
            ),
            view=view,
            mention_author=False,
        )
        return True
    except Exception:
        return False


async def handle_ticket_channel_message(bot, message: discord.Message) -> bool:
    """
    Lightweight non-AI listener inside ticket channels:
    - Records message text to SQLite for transcript export on close
    - Prompts confirmation if customer sends an image while AWAITING_PAYMENT (never auto-marks PAID)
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
        if image_url:
            await maybe_prompt_chat_image_as_proof(message, ticket)
            log_text = f"{content} [Lampiran Gambar]".strip() if content else "[Lampiran Gambar]"
            await store.append_message(message.channel.id, "user", log_text, author_name=str(message.author))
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
                gamepass_id=existing_draft.get("gamepass_id") if existing_draft.get("method") == "gamepass" else None,
                has_server_tag=bool(existing_draft.get("has_server_tag")),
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
    method = draft.get("method")
    method_label = SELF_ORDER_METHOD_LABELS.get(method, method or "-")
    robux = draft.get("robux_amount")
    robux_text = f"{format_robux_amount(int(robux))} Robux" if robux else "-"
    pay_method = str(draft.get("payment_method") or "qris_id").lower()
    if pay_method == "bank" and draft.get("subtotal_idr"):
        paid_nominal = int(draft["subtotal_idr"])
        pay_label = "Transfer Bank"
    elif pay_method == "qris_foreign":
        paid_nominal = int(draft.get("total_idr") or 0)
        pay_label = "QRIS Luar Negeri"
    else:
        paid_nominal = int(draft.get("total_idr") or 0)
        pay_label = "QRIS Indonesia"
    total_text = format_rupiah(paid_nominal) if paid_nominal else "-"
    roblox_username = draft.get("roblox_username") or "-"

    desc_lines = [
        f"• **Item:** **{robux_text}** ({method_label}) — **{total_text}** *({pay_label})*",
    ]
    if order_number and order_url:
        desc_lines.append(f"• **Link Order Web:** [Buka `{order_number}`]({order_url})")
    if method == "gamepass" and draft.get("gamepass_id"):
        gp_id = draft["gamepass_id"]
        desc_lines.append(f"• **Link Gamepass:** [Buka Gamepass](https://www.roblox.com/game-pass/{gp_id})")
    desc_lines.append(f"• **Bukti:** [Lihat Lampiran]({image_url})")

    if web_paid_synced:
        embed_title = f"✅ Bukti TF Tersimpan — `{order_number}` PAID"
        embed_color = 0x2ECC71
        desc_lines.append("\nOrder otomatis **PAID** & dikunci — admin segera proses pesanan kamu!")
    else:
        embed_title = "⚠️ Bukti TF Masuk — Perlu Cek Sync Web"
        embed_color = 0xF59E0B
        desc_lines.append(f"\nGagal sync ke web (`{sync_error}`) — admin akan verifikasi manual.")

    from .views import TicketProofAdminView

    summary_embed = discord.Embed(
        title=embed_title,
        description="\n".join(desc_lines),
        color=embed_color,
        timestamp=datetime.now(timezone.utc),
    )
    summary_embed.add_field(name="Order Number", value=format_copy_codeblock(order_number), inline=True)
    summary_embed.add_field(name="Username Roblox", value=format_copy_codeblock(roblox_username), inline=True)
    if method == "gamepass" and draft.get("gamepass_id"):
        summary_embed.add_field(name="Gamepass ID", value=format_copy_codeblock(draft["gamepass_id"]), inline=True)
    summary_embed.set_thumbnail(url=image_url)
    await channel.send(
        content=f"Mantap kak {author.mention}! Bukti pembayaran udah diterima. {role_mentions}".strip(),
        embed=summary_embed,
        view=TicketProofAdminView(),
    )

    await _sync_ticket_summary_to_web(bot, updated_ticket or ticket, draft, closed=False)

    if web_paid_synced:
        return True, f"Bukti pembayaran tersimpan & status order `{order_number}` otomatis berubah jadi **PAID**! 🎉"
    return False, f"Bukti masuk ke ticket Discord, tapi sync ke web gagal: {sync_error}"


AUTO_CLOSE_AFTER_COMPLETE_SECONDS = 4 * 3600  # 4 hours if customer hasn't rated
AUTO_CLOSE_AFTER_RATING_SECONDS = 3 * 3600  # 3 hours after customer submits rating

METHOD_TO_RATING_PRODUCT = {
    "group": "Robux Payout",
    "gamepass": "Robux Gamepass",
    "send": "Robux Visend",
}


async def complete_ticket_order(
    bot,
    channel: discord.TextChannel,
    admin_user: discord.abc.User,
) -> tuple[bool, str]:
    """
    Admin-only action triggered by '✅ Selesai Pesanan':
    1. Sends Success Invoice + Rating Form (RatingRequestView) to BOTH customer DM and ticket channel.
    2. Schedules ticket auto-close in 1 hour; if customer hasn't rated by then, auto-submits
       5 stars with comment 'Terima Kasih Admin!!'.
    """
    store = get_ticket_store()
    ticket = await store.get_ticket(channel.id)
    if not ticket:
        return False, "Ticket tidak ditemukan di database lokal."
    if ticket.get("status") == "CLOSED":
        return False, "Ticket ini sudah ditutup."
    if ticket.get("status") == "COMPLETED":
        return False, "Pesanan di ticket ini sudah ditandai selesai sebelumnya."

    draft = await store.get_draft(channel.id) or {}
    guild = channel.guild
    customer_id = int(ticket["user_id"])
    method = str(draft.get("method") or "").strip().lower()
    product_name = METHOD_TO_RATING_PRODUCT.get(method, "Robux Order")
    robux_amount = int(draft.get("robux_amount") or 0)
    total_idr = int(draft.get("total_idr") or draft.get("subtotal_idr") or 0)
    formatted_price = format_rupiah(total_idr) if total_idr > 0 else "Rp 0"
    web_order_number = draft.get("order_number") or "-"
    roblox_username = draft.get("roblox_username") or "-"
    rating_order_id = get_next_rating_order_id(guild.id)

    completed_ts = now_ts()
    auto_close_ts = completed_ts + AUTO_CLOSE_AFTER_COMPLETE_SECONDS
    completed_dt = datetime.fromtimestamp(completed_ts, tz=timezone.utc)

    # Sync order status -> 'done' on MedusaBlox web DB (without duplicating payment proof attachment)
    web_done_note = ""
    if web_order_number and web_order_number != "-":
        ok_done, msg_done = await mark_web_order_done(getattr(bot, "http_session", None), web_order_number)
        if ok_done:
            web_done_note = f" {msg_done}"
        else:
            web_done_note = f" ⚠️ {msg_done}"
            print(f"⚠️ [Ticket Complete] {msg_done} ch={channel.id}")

    # 1. Invoice Success Embed
    invoice_embed = discord.Embed(
        title="🧾 Invoice Pesanan Selesai — MedusaBlox",
        description=(
            f"Yeay! Pesanan kamu sudah **SELESAI** diproses oleh {admin_user.mention} 🎉\n"
            "Terima kasih banyak sudah order di MedusaBlox!"
        ),
        color=0x2ECC71,
        timestamp=completed_dt,
    )
    invoice_embed.add_field(name="Status", value="✅ **SELESAI / SUCCESS**", inline=True)
    invoice_embed.add_field(name="Order ID Rating", value=format_copy_codeblock(rating_order_id), inline=True)
    invoice_embed.add_field(name="Order Web", value=format_copy_codeblock(web_order_number), inline=True)
    invoice_embed.add_field(name="Username Roblox", value=format_copy_codeblock(roblox_username), inline=True)
    invoice_embed.add_field(
        name="Produk & Jumlah",
        value=f"**{product_name}**" + (f" ({format_robux_amount(robux_amount)} Robux)" if robux_amount > 0 else ""),
        inline=True,
    )
    invoice_embed.add_field(name="Total Bayar", value=f"💵 **{formatted_price}**", inline=True)
    invoice_embed.add_field(name="Admin Handler", value=admin_user.mention, inline=True)
    invoice_embed.add_field(name="Waktu Selesai", value=format_datetime_gmt7(completed_dt), inline=True)
    auto_close_dt = datetime.fromtimestamp(auto_close_ts, tz=timezone.utc)
    complete_hours = max(1, AUTO_CLOSE_AFTER_COMPLETE_SECONDS // 3600)
    rating_hours = max(1, AUTO_CLOSE_AFTER_RATING_SECONDS // 3600)
    invoice_embed.set_footer(
        text=f"MedusaBlox • Ticket otomatis ditutup dalam {complete_hours} jam ({format_datetime_gmt7(auto_close_dt)})"
    )

    # 2. Rating Form Embed (exact format of medusa_bot/rating.py)
    rating_embed = discord.Embed(
        title="⭐ Beri Rating & Ulasan",
        description=(
            f"Halo <@{customer_id}>! Terima kasih telah berbelanja di **{guild.name}**.\n"
            "Silakan pilih **rating bintang (1 sampai 5)** pada menu dropdown di bawah "
            "dan tuliskan ulasan/testimoni kamu.\n\n"
            f"⏳ *Ticket ini akan otomatis ditutup <t:{auto_close_ts}:R> ({complete_hours} jam), "
            f"atau {rating_hours} jam setelah kamu selesai mengisi rating. "
            "Jika belum sempat mengisi rating hingga batas waktu, sistem otomatis mengirimkan rating ⭐⭐⭐⭐⭐.*"
        ),
        color=0x2B2D31,
        timestamp=completed_dt,
    )
    rating_embed.add_field(name="🧾 Order ID", value=f"`{rating_order_id}`", inline=True)
    rating_embed.add_field(name="📦 Produk", value=product_name, inline=True)
    rating_embed.add_field(name="💰 Harga", value=f"💵 {formatted_price}", inline=True)
    rating_embed.add_field(name="🛡️ Admin Handler", value=admin_user.mention, inline=True)
    rating_embed.add_field(name="🌐 Server Asal", value=guild.name, inline=True)
    rating_embed.set_footer(text="Pilih bintang 1 - 5 pada dropdown di bawah untuk mengirim testimoni.")

    from ..rating import RatingRequestView

    # Send to ticket channel
    ticket_msg = await channel.send(
        content=f"🎉 <@{customer_id}> pesanan kamu udah **SELESAI**! Cek invoice & isi rating di bawah ya kak:",
        embeds=[invoice_embed, rating_embed],
        view=RatingRequestView(),
    )

    # Send to customer DM (best effort — never fails completion if customer closed DMs)
    dm_msg = None
    dm_status_note = "Terkirim ke DM user & channel ticket."
    try:
        user_obj = bot.get_user(customer_id) or await bot.fetch_user(customer_id)
        if user_obj:
            dm_msg = await user_obj.send(
                embeds=[invoice_embed, rating_embed],
                view=RatingRequestView(),
            )
    except discord.Forbidden:
        dm_status_note = "Terkirim di channel ticket (DM user terkunci/private)."
    except Exception as e:
        dm_status_note = f"Terkirim di channel ticket (DM gagal: {e})."

    base_session = {
        "order_id": rating_order_id,
        "product": product_name,
        "price": formatted_price,
        "admin_id": admin_user.id,
        "admin_mention": admin_user.mention,
        "guild_id": guild.id,
        "guild_name": guild.name,
        "ticket_channel_id": channel.id,
    }
    save_rating_session(
        ticket_msg.id,
        {
            **base_session,
            "sibling_channel_id": dm_msg.channel.id if dm_msg else None,
            "sibling_message_id": dm_msg.id if dm_msg else None,
        },
    )
    if dm_msg:
        save_rating_session(
            dm_msg.id,
            {
                **base_session,
                "sibling_channel_id": ticket_msg.channel.id,
                "sibling_message_id": ticket_msg.id,
            },
        )

    updated_ticket = await store.update_ticket(
        channel.id,
        status="COMPLETED",
        ai_paused=1,
        completed_at=completed_ts,
        auto_close_at=auto_close_ts,
        rating_submitted=0,
        rating_order_id=rating_order_id,
        rating_admin_id=str(admin_user.id),
        rating_ticket_message_id=str(ticket_msg.id),
        rating_dm_message_id=str(dm_msg.id) if dm_msg else None,
        escalated_reason=f"Pesanan selesai oleh {admin_user} (auto-close {complete_hours} jam)",
    )
    await store.append_message(
        channel.id,
        "admin",
        f"[Pesanan Selesai] Invoice #{rating_order_id} ({web_order_number}) & rating dikirim. Auto-close dalam {complete_hours} jam.",
        author_name=str(admin_user),
    )

    await _sync_ticket_summary_to_web(bot, updated_ticket or ticket, draft, closed=False)
    return True, f"Pesanan selesai!{web_done_note} Invoice & form rating {dm_status_note} Ticket auto-close dalam {complete_hours} jam (atau {rating_hours} jam setelah rating)."


async def schedule_ticket_auto_close_after_rating(
    bot,
    ticket_channel_id: int,
) -> Optional[int]:
    """
    Called immediately when a customer submits a rating for a ticket (via ticket channel or DM).
    Schedules/resets the ticket auto-close timer to 3 hours from rating completion.
    """
    store = get_ticket_store()
    ticket = await store.get_ticket(int(ticket_channel_id))
    if not ticket or ticket.get("status") == "CLOSED":
        return None

    now = now_ts()
    auto_close_ts = now + AUTO_CLOSE_AFTER_RATING_SECONDS
    rating_hours = max(1, AUTO_CLOSE_AFTER_RATING_SECONDS // 3600)

    await store.update_ticket(
        int(ticket_channel_id),
        status="COMPLETED",
        ai_paused=1,
        rating_submitted=1,
        completed_at=ticket.get("completed_at") or now,
        auto_close_at=auto_close_ts,
        escalated_reason=f"Customer selesai rating (auto-close {rating_hours} jam)",
    )
    await store.append_message(
        int(ticket_channel_id),
        "user",
        f"[Rating Terkirim] Auto-close ticket dijadwalkan dalam {rating_hours} jam.",
        author_name=str(ticket.get("username") or "Customer"),
    )

    try:
        ch = bot.get_channel(int(ticket_channel_id))
        if ch is None:
            ch = await bot.fetch_channel(int(ticket_channel_id))
        if isinstance(ch, discord.TextChannel):
            await ch.send(
                f"⭐ Terima kasih atas rating & ulasannya kak! Ticket ini akan otomatis ditutup <t:{auto_close_ts}:R> (**{rating_hours} jam**)."
            )
    except Exception:
        pass

    return auto_close_ts


async def run_ticket_auto_close_sweep(bot) -> None:
    """
    Runs every 60 seconds:
    - Finds COMPLETED tickets whose 1-hour auto_close_at has passed.
    - If customer hasn't submitted a rating yet, automatically posts a 5-star rating
      with comment 'Terima Kasih Admin!!' to the rating log channel(s).
    - Automatically closes the ticket channel & archives transcript.
    """
    store = get_ticket_store()
    due_tickets = await store.list_tickets_due_for_auto_close()
    if not due_tickets:
        return

    from ..rating import broadcast_rating_testimonial

    for ticket in due_tickets:
        channel_id = int(ticket["channel_id"])
        guild_id = int(ticket["guild_id"])
        try:
            was_already_rated = int(ticket.get("rating_submitted") or 0) == 1
            # 1. Auto 5-star rating if customer didn't respond within deadline
            if not was_already_rated:
                draft = await store.get_draft(channel_id) or {}
                guild = bot.get_guild(guild_id)
                guild_name = guild.name if guild else "MedusaBlox"
                customer_id = int(ticket["user_id"])
                user_obj = bot.get_user(customer_id)
                if not user_obj:
                    try:
                        user_obj = await bot.fetch_user(customer_id)
                    except Exception:
                        user_obj = None

                buyer_mention = user_obj.mention if user_obj else f"<@{customer_id}>"
                buyer_avatar = str(user_obj.display_avatar.url) if user_obj else None
                method = str(draft.get("method") or "").strip().lower()
                product_name = METHOD_TO_RATING_PRODUCT.get(method, "Robux Order")
                total_idr = int(draft.get("total_idr") or draft.get("subtotal_idr") or 0)
                price_display = format_rupiah(total_idr) if total_idr > 0 else "Rp 0"
                order_id = ticket.get("rating_order_id") or get_next_rating_order_id(guild_id)
                admin_id = ticket.get("rating_admin_id")
                admin_mention = f"<@{admin_id}>" if admin_id else "Admin MedusaBlox"

                sent_count, v2_components, _desc, thank_you_embed = await broadcast_rating_testimonial(
                    bot,
                    buyer_mention=buyer_mention,
                    buyer_avatar_url=buyer_avatar,
                    order_id=str(order_id),
                    product_name=product_name,
                    price_display=price_display,
                    admin_mention=admin_mention,
                    origin_guild_id=guild_id,
                    origin_guild_name=guild_name,
                    rating_value=5,
                    comment_text="Terima Kasih Admin!!",
                )
                print(
                    f"⭐ [Ticket Auto-Rating] ch={channel_id} order={order_id} "
                    f"rating=5 comment='Terima Kasih Admin!!' sent={sent_count}"
                )
                await store.update_ticket(channel_id, rating_submitted=1)

                # Also sync the DM rating message so it no longer shows a stale dropdown
                dm_mid = ticket.get("rating_dm_message_id")
                if dm_mid and str(dm_mid).isdigit() and user_obj is not None:
                    try:
                        dm_ch = user_obj.dm_channel or await user_obj.create_dm()
                        dm_route = discord.http.Route(
                            "PATCH",
                            "/channels/{channel_id}/messages/{message_id}",
                            channel_id=dm_ch.id,
                            message_id=int(dm_mid),
                        )
                        try:
                            await bot.http.request(
                                dm_route,
                                json={
                                    "flags": 32768,
                                    "content": "",
                                    "embeds": [],
                                    "components": v2_components,
                                },
                            )
                        except Exception:
                            await dm_ch.get_partial_message(int(dm_mid)).edit(
                                content=None,
                                embed=thank_you_embed,
                                view=None,
                            )
                    except Exception:
                        pass

            # Clean up pending rating sessions for this ticket
            for msg_key in ("rating_ticket_message_id", "rating_dm_message_id"):
                mid = ticket.get(msg_key)
                if mid and str(mid).isdigit():
                    delete_rating_session(int(mid))

            # 2. Auto-close the ticket channel
            guild = bot.get_guild(guild_id)
            channel = guild.get_channel(channel_id) if guild else bot.get_channel(channel_id)
            if isinstance(channel, discord.TextChannel):
                close_reason = (
                    f"Auto-close otomatis {max(1, AUTO_CLOSE_AFTER_RATING_SECONDS // 3600)} jam setelah customer selesai rating"
                    if was_already_rated
                    else f"Auto-close otomatis {max(1, AUTO_CLOSE_AFTER_COMPLETE_SECONDS // 3600)} jam setelah pesanan selesai"
                )
                await close_ticket_channel(
                    bot=bot,
                    channel=channel,
                    closed_by=bot.user,
                    reason=close_reason,
                )
            else:
                await store.update_ticket(channel_id, status="CLOSED", closed_at=now_ts())
        except Exception as e:
            print(f"⚠️ [Ticket Auto-Close] Error ch={channel_id}: {e}")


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
            "gamepass_id": draft.get("gamepass_id") if draft else None,
            "roblox_username": draft.get("roblox_username") if draft else None,
            "method": draft.get("method") if draft else None,
            "robux_amount": draft.get("robux_amount") if draft else None,
            "total_idr": draft.get("total_idr") if draft else None,
            "is_locked": bool(draft.get("is_locked")) if draft else False,
        },
        "ai_turns": int(ticket.get("ai_turn_count") or 0),
        "prompt_tokens": int(ticket.get("prompt_tokens") or 0),
        "cached_tokens": int(ticket.get("cached_tokens") or 0),
        "completion_tokens": int(ticket.get("completion_tokens") or 0),
        "estimated_cost_usd": float(ticket.get("estimated_cost_usd") or 0.0),
        "ai_model": ticket.get("ai_model"),
        "escalated_reason": ticket.get("escalated_reason"),
        "transcript_excerpt": transcript_excerpt,
        "opened_at": opened_iso,
        "closed_at": closed_iso,
    }
    asyncio.create_task(push_ticket_summary(session, payload))
