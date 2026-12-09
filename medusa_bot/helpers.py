import asyncio
import io
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional, Union

import aiohttp
import discord
import qrcode
from discord import app_commands
from discord.ext import commands
from PIL import Image, ImageDraw, ImageFont

from .config import (
    ADMIN_FEE_RATE,
    BANK_TRANSFER_ACCOUNT_HOLDER,
    BANK_TRANSFER_ACCOUNTS,
    BANK_TRANSFER_MIN_AMOUNT_IDR,
    CALC_MIN_ROBUX,
    CALC_RATES,
    CALC_TYPE_ICONS,
    CALC_TYPE_LABELS,
    CALC_TYPE_ORDER,
    COMMISSION_API,
    ENABLE_MEMBERS_INTENT,
    HTTP_TIMEOUT_SECONDS,
    LEADERBOARD_API,
    MARKETPLACE_ORDER_API,
    MARKETPLACE_UPLOAD_PAYMENT_API,
    ROBLOX_API_KEY,
    ROBLOX_EXTERNAL_ORDER_API,
    ROBLOX_EXTERNAL_UPLOAD_PAYMENT_API,
    ROBLOX_GROUP_IDS,
    ROBLOX_USER_LOOKUP_API,
    delete_sticky_config,
    get_admin_fee_rate,
    get_autodelete_config,
    get_bulk_discount_config,
    get_calc_min_robux,
    get_calc_rates,
    get_dm_order_session,
    get_guild_config,
    get_order_role_ids,
    get_remote_roblox_groups,
    get_server_tag_discount_config,
    get_sticky_config,
    load_config,
    save_dm_order_session,
    set_autodelete_config,
    set_sticky_config,
)


def crc16_ccitt_false(input_str: str) -> int:
    crc = 0xFFFF
    for ch in input_str:
        crc ^= ord(ch) << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if (crc & 0x8000) != 0 else (crc << 1) & 0xFFFF
    return crc


def pad2(n: int) -> str:
    return str(n).zfill(2)


def crc16_hex(input_str: str) -> str:
    crc = crc16_ccitt_false(input_str)
    return format(crc, "04X")


# Keep crc16 for backwards compatibility
crc16 = crc16_hex


def parse_merchant_name_from_qris_payload(qris_data: str) -> Optional[str]:
    clean = str(qris_data or "").replace("\r", "").replace("\n", "").strip()
    if not clean:
        return None

    # Sequential TLV parse first for accurate Tag 59 extraction
    idx = 0
    while idx + 4 <= len(clean):
        tag = clean[idx : idx + 2]
        try:
            length = int(clean[idx + 2 : idx + 4])
        except ValueError:
            break
        val_start = idx + 4
        val_end = val_start + length
        if val_end > len(clean):
            break
        if tag == "59":
            name = clean[val_start:val_end].strip()
            if name:
                return name
        idx = val_end

    # Fallback to direct substring search matching TS logic
    tag = "59"
    tag_index = clean.find(tag)
    if tag_index == -1:
        return None

    length_index = tag_index + len(tag)
    length_str = clean[length_index : length_index + 2]
    try:
        length = int(length_str)
    except ValueError:
        return None
    if length <= 0:
        return None

    value_index = length_index + 2
    merchant_name = clean[value_index : value_index + length]
    name = merchant_name.strip()
    return name if name else None


def calculate_qris_admin_fee(nominal: Union[int, float]) -> int:
    try:
        base_amount = max(0, round(float(nominal or 0)))
    except (ValueError, TypeError):
        base_amount = 0
    if not base_amount:
        return 0
    return math.ceil(base_amount * get_admin_fee_rate())


def calculate_qris_total_with_admin_fee(nominal: Union[int, float]) -> int:
    try:
        base_amount = max(0, round(float(nominal or 0)))
    except (ValueError, TypeError):
        base_amount = 0
    if not base_amount:
        return 0
    return base_amount + calculate_qris_admin_fee(base_amount)


def apply_admin_fee(amount: int) -> int:
    return calculate_qris_total_with_admin_fee(amount)


def is_bank_transfer_eligible(amount_idr: Union[int, float]) -> bool:
    try:
        return int(round(float(amount_idr or 0))) >= BANK_TRANSFER_MIN_AMOUNT_IDR
    except (TypeError, ValueError):
        return False


def format_bank_transfer_accounts_block() -> str:
    lines = [
        f"• **{acc['bank']}:** `{acc['account_number']}`"
        for acc in BANK_TRANSFER_ACCOUNTS
    ]
    lines.append(f"• **A.n.:** `{BANK_TRANSFER_ACCOUNT_HOLDER}`")
    return "\n".join(lines)


def format_discount_percent(percent: float) -> str:
    formatted = f"{float(percent):.2f}".rstrip("0").rstrip(".")
    return formatted or "0"


def calculate_bulk_discounted_subtotal(
    robux_amount: int,
    unit_rate_per_1k: int,
    has_server_tag: bool = False,
) -> dict:
    """
    Deterministic Discord pricing with automatic Bulk Discount and/or
    Server Tag ('Anak Medusa') Discount. Matches Laravel DiscordBotConfigService::calculateDiscordOrderPricing.
    """
    amt = max(0, int(robux_amount or 0))
    rate_1k = max(0, int(unit_rate_per_1k or 0))
    base_subtotal = int(math.ceil(amt * rate_1k / 1000)) if (amt > 0 and rate_1k > 0) else 0

    bulk_cfg = get_bulk_discount_config()
    bulk_enabled = bool(bulk_cfg.get("enabled", True))
    bulk_min = int(bulk_cfg.get("min_robux", 10000))
    bulk_pct = float(bulk_cfg.get("discount_percent", 2.0))

    tag_cfg = get_server_tag_discount_config()
    tag_enabled = bool(tag_cfg.get("enabled", True))
    tag_min = int(tag_cfg.get("min_robux", 1000))
    tag_pct = float(tag_cfg.get("discount_percent", 1.0))
    stack_with_bulk = bool(tag_cfg.get("stack_with_bulk", False))

    bulk_eligible = bulk_enabled and bulk_pct > 0 and amt >= bulk_min and base_subtotal > 0
    tag_eligible = bool(has_server_tag) and tag_enabled and tag_pct > 0 and amt >= tag_min and base_subtotal > 0

    applied_pct = 0.0
    rate_note = None
    discount_source = None

    if bulk_eligible and tag_eligible:
        if stack_with_bulk:
            applied_pct = min(50.0, round(bulk_pct + tag_pct, 2))
            rate_note = (
                f"Discord Bulk {format_discount_percent(bulk_pct)}% + "
                f"Tag Anak Medusa {format_discount_percent(tag_pct)}%"
            )
            discount_source = "bulk+server_tag"
        elif tag_pct > bulk_pct:
            applied_pct = tag_pct
            min_label = f"{tag_min:,}".replace(",", ".")
            rate_note = f"Discord Tag Anak Medusa {format_discount_percent(tag_pct)}% (>={min_label} Robux)"
            discount_source = "server_tag"
        else:
            applied_pct = bulk_pct
            min_label = f"{bulk_min:,}".replace(",", ".")
            rate_note = f"Discord Bulk Discount {format_discount_percent(bulk_pct)}% (>={min_label} Robux)"
            discount_source = "bulk"
    elif bulk_eligible:
        applied_pct = bulk_pct
        min_label = f"{bulk_min:,}".replace(",", ".")
        rate_note = f"Discord Bulk Discount {format_discount_percent(bulk_pct)}% (>={min_label} Robux)"
        discount_source = "bulk"
    elif tag_eligible:
        applied_pct = tag_pct
        min_label = f"{tag_min:,}".replace(",", ".")
        rate_note = f"Discord Tag Anak Medusa {format_discount_percent(tag_pct)}% (>={min_label} Robux)"
        discount_source = "server_tag"

    if applied_pct > 0 and base_subtotal > 0:
        discount_idr = int(math.floor(base_subtotal * (applied_pct / 100.0)))
        subtotal_idr = max(1, base_subtotal - discount_idr)
        return {
            "base_subtotal_idr": base_subtotal,
            "discount_percent": applied_pct,
            "discount_idr": discount_idr,
            "discount_source": discount_source,
            "subtotal_idr": subtotal_idr,
            "is_custom_rate": True,
            "rate_note": rate_note,
            "min_robux": bulk_min,
        }

    return {
        "base_subtotal_idr": base_subtotal,
        "discount_percent": 0.0,
        "discount_idr": 0,
        "discount_source": None,
        "subtotal_idr": base_subtotal,
        "is_custom_rate": False,
        "rate_note": None,
        "min_robux": bulk_min,
    }


def convert_idr_to_robux_with_bulk_discount(
    budget_idr: int,
    unit_rate_per_1k: int,
    round_up: bool = False,
    has_server_tag: bool = False,
) -> tuple[int, bool]:
    """
    Converts an IDR budget to Robux, automatically accounting for the best applicable
    Discord discount (Bulk Discount and/or Server Tag 'Anak Medusa' Discount).
    Returns (robux_amount, is_discounted).
    """
    budget = max(0, int(budget_idr or 0))
    rate_1k = max(0, int(unit_rate_per_1k or 0))
    if budget <= 0 or rate_1k <= 0:
        return 0, False

    normal_robux = int(math.ceil(budget * 1000 / rate_1k)) if round_up else int(math.floor(budget * 1000 / rate_1k))
    bulk_cfg = get_bulk_discount_config()
    tag_cfg = get_server_tag_discount_config()

    tiers: list[tuple[int, float]] = []
    bulk_ok = bool(bulk_cfg.get("enabled", True)) and float(bulk_cfg.get("discount_percent") or 0) > 0
    tag_ok = bool(has_server_tag) and bool(tag_cfg.get("enabled", True)) and float(tag_cfg.get("discount_percent") or 0) > 0
    b_min = int(bulk_cfg.get("min_robux", 10000))
    b_pct = float(bulk_cfg.get("discount_percent", 2.0))
    t_min = int(tag_cfg.get("min_robux", 1000))
    t_pct = float(tag_cfg.get("discount_percent", 1.0))

    if bulk_ok and tag_ok and bool(tag_cfg.get("stack_with_bulk", False)):
        tiers.append((max(b_min, t_min), min(50.0, round(b_pct + t_pct, 2))))
    if bulk_ok:
        tiers.append((b_min, b_pct))
    if tag_ok:
        tiers.append((t_min, t_pct))

    # Try highest discount % first so customer gets maximum Robux for their budget
    tiers.sort(key=lambda item: item[1], reverse=True)
    for tier_min, tier_pct in tiers:
        effective_rate_1k = rate_1k * (1.0 - (tier_pct / 100.0))
        if effective_rate_1k <= 0:
            continue
        disc_robux = (
            int(math.ceil(budget * 1000 / effective_rate_1k))
            if round_up
            else int(math.floor(budget * 1000 / effective_rate_1k))
        )
        if not round_up:
            while disc_robux >= tier_min:
                check = calculate_bulk_discounted_subtotal(disc_robux, rate_1k, has_server_tag=has_server_tag)
                if check["subtotal_idr"] <= budget:
                    break
                disc_robux -= 1
        if disc_robux >= tier_min:
            return disc_robux, True

    return normal_robux, False


def build_dynamic_qris_payload(static_payload: str, nominal: Union[int, float]) -> Optional[str]:
    clean = str(static_payload or "").replace("\r", "").replace("\n", "").strip()
    if not clean:
        return None

    amount = calculate_qris_total_with_admin_fee(nominal)
    if not amount:
        return None

    if len(clean) < 8:
        return None

    # Keep POI static (010211). Acquirers like ShopeePay validate POI=12 (dynamic) QRs
    # against a server-registered reference (Tag 62.05); a client-built dynamic QR has none
    # and gets rejected as "expired". Static QR + Tag 54 pre-fills the amount without that lookup.
    qris_without_crc = clean[:-4]

    parts = qris_without_crc.split("5802ID")
    if len(parts) != 2:
        return None

    amount_str = f"{amount}.00"
    amount_tag = f"54{pad2(len(amount_str))}{amount_str}"

    payload = f"{parts[0]}{amount_tag}5802ID{parts[1]}"
    final_crc = crc16_hex(payload)
    return f"{payload}{final_crc}"


def make_dynamic_qris(static: str, amount: int) -> str:
    clean = str(static or "").replace("\r", "").replace("\n", "").strip()
    if len(clean) < 8:
        raise ValueError("Payload QRIS terlalu pendek")
    qris_without_crc = clean[:-4]
    parts = qris_without_crc.split("5802ID")
    if len(parts) != 2:
        raise ValueError("Format payload QRIS tidak dikenali")
    amount_str = f"{amount}.00"
    amount_tag = f"54{len(amount_str):02d}{amount_str}"
    payload = f"{parts[0]}{amount_tag}5802ID{parts[1]}"
    return payload + crc16_hex(payload)


def validate_qris(payload: str) -> bool:
    clean = str(payload or "").replace("\r", "").replace("\n", "").strip()
    return (
        clean.startswith("000201")
        and "5802ID" in clean
        and len(clean) > 50
        and ("010211" in clean or "010212" in clean)
    )


def format_rupiah(amount: int) -> str:
    return "Rp {:,.0f}".format(amount).replace(",", ".")


def get_configured_roblox_groups(config_type: str = "community") -> list:
    """
    Parses Roblox groups configuration for either 'community' or 'reseller'.
    - For 'community': checks COMMUNITY_GROUPS_FILE, community_groups.json, roblox_groups.json, or ROBLOX_GROUP_IDS.
    - For 'reseller': checks RESELLER_GROUPS_FILE, reseller_groups.json, or RESELLER_GROUP_IDS.

    Returns list of dicts:
    [{"group_id": "35619375", "name": "Group Name", "min_days": 3}, ...]
    """
    groups = []
    seen = set()

    # Prioritize remote Roblox groups managed from MedusaBlox Control Plane if configured
    remote_groups = get_remote_roblox_groups(config_type=config_type)
    if remote_groups:
        for item in remote_groups:
            if isinstance(item, dict) and item.get("group_id"):
                gid = str(item["group_id"]).strip()
                name = str(item["name"]).strip() if item.get("name") else None
                duration = int(item.get("min_days", item.get("duration", 3)))
                if gid and gid not in seen:
                    seen.add(gid)
                    groups.append({
                        "group_id": gid,
                        "name": name,
                        "min_days": duration,
                    })
        if groups:
            return groups

    if config_type == "reseller":
        json_env_file = os.getenv("RESELLER_GROUPS_FILE")
        possible_files = [json_env_file, "reseller_groups.json"]
        env_ids = os.getenv("RESELLER_GROUP_IDS", "")
    else:
        json_env_file = os.getenv("COMMUNITY_GROUPS_FILE") or os.getenv("ROBLOX_GROUPS_FILE")
        possible_files = [json_env_file, "community_groups.json", "roblox_groups.json"]
        env_ids = ROBLOX_GROUP_IDS

    loaded_data = None
    for filepath in possible_files:
        if filepath and os.path.exists(filepath):
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    loaded_data = json.load(f)
                log_debug("get_configured_roblox_groups.loaded_json", config_type=config_type, file=filepath, count=len(loaded_data) if isinstance(loaded_data, list) else 0)
                break
            except Exception as e:
                log_debug("get_configured_roblox_groups.json_error", config_type=config_type, file=filepath, error=str(e))

    if loaded_data is None and env_ids:
        raw = env_ids.strip()
        if raw.startswith("[") or raw.startswith("{"):
            try:
                loaded_data = json.loads(raw)
            except Exception:
                pass
        elif os.path.exists(raw):
            try:
                with open(raw, "r", encoding="utf-8") as f:
                    loaded_data = json.load(f)
            except Exception:
                pass

    if isinstance(loaded_data, list):
        for item in loaded_data:
            if isinstance(item, dict) and "group_id" in item:
                gid = str(item["group_id"]).strip()
                name = str(item["name"]).strip() if item.get("name") else None
                duration = int(item.get("duration", item.get("min_days", 3)))
                if gid and gid not in seen:
                    seen.add(gid)
                    groups.append({
                        "group_id": gid,
                        "name": name,
                        "min_days": duration,
                    })
        return groups

    if env_ids:
        for item in env_ids.split(","):
            cleaned = item.strip()
            if not cleaned:
                continue
            if ":" in cleaned:
                parts = cleaned.split(":", 1)
                group_id = parts[0].strip()
                try:
                    min_days = int(parts[1].strip())
                except ValueError:
                    min_days = 3
            else:
                group_id = cleaned
                min_days = 3

            if group_id and group_id not in seen:
                seen.add(group_id)
                groups.append({
                    "group_id": group_id,
                    "name": None,
                    "min_days": min_days,
                })
    return groups


def get_configured_reseller_groups() -> list:
    return get_configured_roblox_groups(config_type="reseller")


def get_configured_roblox_group_ids() -> list:
    return [g["group_id"] for g in get_configured_roblox_groups()]


async def get_roblox_user_avatar_url(session: aiohttp.ClientSession, user_id: int, size: str = "75x75") -> Optional[str]:
    url = f"https://thumbnails.roblox.com/v1/users/avatar-headshot?userIds={user_id}&size={size}&format=Png&isCircular=false"
    try:
        async with session.get(url) as resp:
            if resp.status == 200:
                data = await resp.json()
                items = data.get("data") or []
                if items and items[0].get("state") == "Completed":
                    return items[0].get("imageUrl")
    except Exception as e:
        log_debug("get_roblox_user_avatar_url.error", user_id=user_id, error=str(e))
    return None


async def get_roblox_group_names(session: aiohttp.ClientSession, group_ids: list) -> dict:
    group_names = {}
    if not group_ids:
        return group_names

    chunk_size = 50
    for i in range(0, len(group_ids), chunk_size):
        chunk = group_ids[i:i + chunk_size]
        url = f"https://groups.roblox.com/v1/groups?groupIds={','.join(chunk)}"
        try:
            async with session.get(url) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    for item in data.get("data") or []:
                        g_id = str(item.get("id"))
                        g_name = item.get("name")
                        if g_id and g_name:
                            group_names[g_id] = g_name
        except Exception as e:
            log_debug("get_roblox_group_names.error", chunk=chunk, error=str(e))

    return group_names


MONTH_NAMES_ID = [
    "", "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember"
]


def format_roblox_join_date(dt_utc: datetime) -> str:
    dt_gmt7 = dt_utc.astimezone(timezone(timedelta(hours=7)))
    month_str = MONTH_NAMES_ID[dt_gmt7.month]
    return f"{dt_gmt7.day} {month_str} {dt_gmt7.year}"


def format_remaining_time(available_at: datetime, now_utc: datetime) -> str:
    diff = available_at - now_utc
    if diff.total_seconds() <= 0:
        return "eligible now"

    total_seconds = int(diff.total_seconds())
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600
    minutes = (total_seconds % 3600) // 60

    if days > 0:
        if hours > 0:
            return f"eligible in {days} days {hours} hours"
        return f"eligible in {days} days"
    elif hours > 0:
        return f"eligible in {hours} hours"
    elif minutes > 0:
        return f"eligible in {minutes} minutes"
    else:
        return f"eligible in less than a minute"


def build_roblox_group_share_url(group_id: str) -> str:
    return f"https://www.roblox.com/share/g/{group_id}"


def get_order_roles(guild: Optional[discord.Guild]):
    if not guild:
        return []
    roles = []
    for role_id in get_order_role_ids(guild.id):
        role = guild.get_role(role_id)
        if role:
            roles.append(role)
    return roles


def can_use_order_commands(member, guild: Optional[discord.Guild]) -> bool:
    if not guild or not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator:
        return True
    allowed_roles = get_order_roles(guild)
    if not allowed_roles:
        return True
    return any(role in member.roles for role in allowed_roles)


async def ensure_order_command_access(ctx: commands.Context) -> bool:
    if not ctx.guild or not isinstance(ctx.author, discord.Member):
        await ctx.send("❌ Command ini hanya bisa dipakai di server.")
        return False
    allowed_roles = get_order_roles(ctx.guild)
    if can_use_order_commands(ctx.author, ctx.guild):
        return True
    if allowed_roles:
        role_mentions = ", ".join(role.mention for role in allowed_roles)
        await ctx.send(f"❌ Command ini hanya bisa dipakai role {role_mentions} atau admin.")
    else:
        await ctx.send("❌ Command ini tidak bisa dipakai saat ini.")
    return False


async def send_interaction_message(
    interaction: discord.Interaction,
    content: str = None,
    embed: discord.Embed = None,
    view: discord.ui.View = None,
    file: discord.File = None,
    ephemeral: bool = False,
):
    payload = {"ephemeral": ephemeral}
    if content is not None:
        payload["content"] = content
    if embed is not None:
        payload["embed"] = embed
    if view is not None:
        payload["view"] = view
    if file is not None:
        payload["file"] = file

    if interaction.response.is_done():
        await interaction.followup.send(**payload)
        return
    await interaction.response.send_message(**payload)


async def ensure_order_interaction_access(interaction: discord.Interaction) -> bool:
    member = interaction.user
    guild = interaction.guild
    if not guild or not isinstance(member, discord.Member):
        await send_interaction_message(interaction, "❌ Command ini hanya bisa dipakai di server.", ephemeral=True)
        return False
    allowed_roles = get_order_roles(guild)
    if can_use_order_commands(member, guild):
        return True
    if allowed_roles:
        role_mentions = ", ".join(role.mention for role in allowed_roles)
        await send_interaction_message(
            interaction,
            f"❌ Command ini hanya bisa dipakai role {role_mentions} atau admin.",
            ephemeral=True,
        )
    else:
        await send_interaction_message(interaction, "❌ Command ini tidak bisa dipakai saat ini.", ephemeral=True)
    return False


def log_debug(event: str, **kwargs):
    parts = []
    for key, value in kwargs.items():
        if isinstance(value, str):
            value = value.replace("\n", " ").strip()
            if len(value) > 160:
                value = value[:157] + "..."
        parts.append(f"{key}={value}")
    suffix = f" | {' | '.join(parts)}" if parts else ""
    print(f"[Debug] {event}{suffix}")


def normalize_calc_type(raw_type: str = None) -> Optional[str]:
    if not raw_type:
        return "group"

    aliases = {
        "group": "group",
        "groupfund": "group",
        "groupfunds": "group",
        "gf": "group",
        "gamepass": "gamepass",
        "gp": "gamepass",
        "gig": "gig",
        "send": "send",
    }
    return aliases.get(raw_type.lower().replace(" ", "").replace("-", ""))


def parse_calc_value(raw_value: str):
    cleaned = raw_value.lower().replace(".", "").replace(",", "").replace(" ", "")
    if cleaned.endswith("rb"):
        amount_part = cleaned[:-2]
        if not amount_part.isdigit():
            return None
        amount_idr = int(amount_part) * 1000
        return ("idr", amount_idr)

    if cleaned.endswith("k"):
        robux_part = cleaned[:-1]
        if not robux_part.isdigit():
            return None
        robux_amount = int(robux_part) * 1000
        return ("robux", robux_amount)

    if cleaned.isdigit():
        return ("robux", int(cleaned))

    return None


def build_calc_usage_embed() -> discord.Embed:
    rates = get_calc_rates()
    min_robux = get_calc_min_robux()
    rate_lines = [
        f"`{CALC_TYPE_LABELS[t]}` = {format_rupiah(rates.get(t, CALC_RATES[t]))} / 1.000 Robux"
        for t in CALC_TYPE_ORDER
    ]
    embed = discord.Embed(title="🧮 Kalkulator Harga", color=0x1A1F5E)
    embed.description = (
        "**Robux -> IDR**\n"
        "`/calc value:<robux>`\n\n"
        "**IDR -> Robux**\n"
        "`/calc value:<amount>rb`"
    )
    embed.add_field(
        name="Metode yang dihitung",
        value="`Instant Group`, `Gamepass`, `Gig`, `Send`",
        inline=False,
    )
    embed.add_field(
        name="Rate",
        value="\n".join(rate_lines),
        inline=False,
    )
    embed.add_field(
        name="Contoh",
        value="`/calc value:500`\n`/calc value:15k`\n`/calc value:100rb`",
        inline=False,
    )
    embed.set_footer(text=f"Semua metode dihitung sekaligus • Minimum: {min_robux} Robux")
    return embed


def build_calc_result_embed(
    calc_mode: str,
    amount: int,
    has_server_tag: bool = False,
) -> discord.Embed:
    rates = get_calc_rates()
    min_robux = get_calc_min_robux()
    disc_cfg = get_bulk_discount_config()
    disc_enabled = bool(disc_cfg.get("enabled")) and float(disc_cfg.get("discount_percent") or 0) > 0
    disc_min = int(disc_cfg.get("min_robux", 10000))
    disc_pct = float(disc_cfg.get("discount_percent", 2.0))
    disc_pct_label = format_discount_percent(disc_pct)
    disc_min_label = f"{disc_min:,}".replace(",", ".")

    tag_cfg = get_server_tag_discount_config()
    tag_enabled = bool(tag_cfg.get("enabled")) and float(tag_cfg.get("discount_percent") or 0) > 0
    tag_min = int(tag_cfg.get("min_robux", 1000))
    tag_pct = float(tag_cfg.get("discount_percent", 1.0))
    tag_pct_label = format_discount_percent(tag_pct)
    tag_min_label = f"{tag_min:,}".replace(",", ".")

    if calc_mode == "robux":
        embed = discord.Embed(title="🧮 Kalkulator Harga", color=0x2ECC71)
        sample_pricing = calculate_bulk_discounted_subtotal(
            amount,
            rates.get("group", CALC_RATES["group"]),
            has_server_tag=has_server_tag,
        )
        desc = f"**{amount:,} Robux -> IDR**".replace(",", ".")
        if sample_pricing["is_custom_rate"] and sample_pricing.get("rate_note"):
            desc += f"\n🎉 **{sample_pricing['rate_note']} Aktif!**"
        embed.description = desc
        result_lines = []
        for calc_type in CALC_TYPE_ORDER:
            rate = rates.get(calc_type, CALC_RATES[calc_type])
            pricing = calculate_bulk_discounted_subtotal(amount, rate, has_server_tag=has_server_tag)
            total_idr = pricing["subtotal_idr"]
            if pricing["is_custom_rate"] and pricing["discount_idr"] > 0:
                eff_rate = round(total_idr / amount, 2) if amount > 0 else 0
                eff_rate_str = f"{eff_rate:.2f}".rstrip("0").rstrip(".")
                result_lines.append(
                    f"{CALC_TYPE_ICONS[calc_type]} **{CALC_TYPE_LABELS[calc_type]}**\n"
                    f"> ~~{format_rupiah(pricing['base_subtotal_idr'])}~~ **{format_rupiah(total_idr)}** "
                    f"(`Rp{eff_rate_str}/Robux` • Hemat {format_rupiah(pricing['discount_idr'])})"
                )
            else:
                rate_per_robux = math.ceil(rate / 1000)
                result_lines.append(
                    f"{CALC_TYPE_ICONS[calc_type]} **{CALC_TYPE_LABELS[calc_type]}**\n"
                    f"> **{format_rupiah(total_idr)}** (`Rp{rate_per_robux}/Robux`)"
                )
        embed.add_field(name="Hasil", value="\n\n".join(result_lines), inline=False)
        footer_parts = ["Perhitungan IDR dibulatkan ke atas."]
        if not sample_pricing["is_custom_rate"]:
            if tag_enabled:
                footer_parts.append(f"Tag Anak Medusa: ≥ {tag_min_label} R$ diskon {tag_pct_label}%")
            if disc_enabled:
                footer_parts.append(f"Bulk: ≥ {disc_min_label} R$ diskon {disc_pct_label}%")
        embed.set_footer(text=" • ".join(footer_parts))
        return embed

    embed = discord.Embed(title="🧮 Kalkulator Harga", color=0x3498DB)
    embed.description = f"**{format_rupiah(amount)} -> Robux**"
    result_lines = []
    any_disc = False
    for calc_type in CALC_TYPE_ORDER:
        rate = rates.get(calc_type, CALC_RATES[calc_type])
        total_robux, is_disc = convert_idr_to_robux_with_bulk_discount(
            amount,
            rate,
            round_up=False,
            has_server_tag=has_server_tag,
        )
        if is_disc:
            any_disc = True
        suffix = ""
        if total_robux < min_robux:
            suffix = f" • minimum {min_robux}"
        elif is_disc:
            p = calculate_bulk_discounted_subtotal(total_robux, rate, has_server_tag=has_server_tag)
            p_pct = format_discount_percent(float(p.get("discount_percent") or 0))
            suffix = f" • 🎉 termasuk diskon {p_pct}%"
        result_lines.append(
            f"{CALC_TYPE_ICONS[calc_type]} **{CALC_TYPE_LABELS[calc_type]}**\n"
            f"> **{total_robux:,} Robux**{suffix}".replace(",", ".")
        )
    embed.add_field(name="Hasil", value="\n\n".join(result_lines), inline=False)
    footer_parts = ["Estimasi Robux dibulatkan ke bawah."]
    if not any_disc:
        if tag_enabled:
            footer_parts.append(f"Tag Anak Medusa: ≥ {tag_min_label} R$ diskon {tag_pct_label}%")
        if disc_enabled:
            footer_parts.append(f"Bulk: ≥ {disc_min_label} R$ diskon {disc_pct_label}%")
    embed.set_footer(text=" • ".join(footer_parts))
    return embed


def format_datetime_gmt7(dt_utc: datetime) -> str:
    bulan = [
        "Januari", "Februari", "Maret", "April", "Mei", "Juni",
        "Juli", "Agustus", "September", "Oktober", "November", "Desember",
    ]
    jakarta_tz = timezone(timedelta(hours=7))
    local_dt = dt_utc.astimezone(jakarta_tz)
    return f"{local_dt.day:02d} {bulan[local_dt.month - 1]} {local_dt.year} {local_dt.hour:02d}:{local_dt.minute:02d} GMT+7"


def get_embed_field_value(embed: discord.Embed, field_name: str) -> Optional[str]:
    for field in embed.fields:
        if field.name == field_name:
            return field.value
    return None


def parse_robux_amount_input(raw_value: str) -> Optional[int]:
    cleaned = str(raw_value or "").lower().strip()
    cleaned = re.sub(r"\s+", "", cleaned)
    for suffix in ("robux", "rbux", "rbx", "r$"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
            break
    if cleaned.endswith("r") and len(cleaned) > 1 and (cleaned[:-1].replace(".", "").replace(",", "").isdigit() or cleaned[:-1].endswith("k")):
        cleaned = cleaned[:-1]
    if cleaned.endswith("k"):
        number_part = cleaned[:-1].replace(",", ".")
        try:
            val = float(number_part)
            return int(round(val * 1000)) if val > 0 else None
        except ValueError:
            return None
    digits_only = cleaned.replace(".", "").replace(",", "")
    if digits_only.isdigit():
        return int(digits_only)
    return None


def get_message_image_url(message: discord.Message) -> Optional[str]:
    for attachment in message.attachments:
        content_type = attachment.content_type or ""
        lower_name = attachment.filename.lower()
        if content_type.startswith("image/") or lower_name.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            return attachment.url

    for embed in message.embeds:
        if embed.image and embed.image.url:
            return embed.image.url
        if embed.thumbnail and embed.thumbnail.url:
            return embed.thumbnail.url

    return None


def build_message_search_text(message: discord.Message) -> str:
    parts = []
    if message.content:
        parts.append(message.content)
    for embed in message.embeds:
        if embed.title:
            parts.append(embed.title)
        if embed.description:
            parts.append(embed.description)
        for field in embed.fields:
            parts.append(f"{field.name}\n{field.value}")
    return "\n".join(parts)


def normalize_label_text(value: str) -> str:
    cleaned = (value or "").lower()
    cleaned = cleaned.replace("`", "").replace("*", "").replace("_", "").replace("\u200b", "")
    cleaned = cleaned.replace(":", " ").replace("-", " ")
    return " ".join(cleaned.split())


def sanitize_roblox_username(value: Optional[str]) -> Optional[str]:
    if not value:
        return None

    cleaned = value.strip().strip("`").strip()
    cleaned = cleaned.replace("\u200b", "").replace("\u200e", "").replace("\u200f", "")
    cleaned = cleaned.replace("*", "").replace("_ _", "")
    cleaned = cleaned.replace("\\_", "_").replace("\\*", "*").replace("\\`", "`")
    cleaned = cleaned.replace("\\~", "~").replace("\\|", "|")
    cleaned = cleaned.replace("\\", "")

    import re
    match = re.search(r"[A-Za-z0-9_]{3,20}", cleaned)
    if match:
        return match.group(0)
    return cleaned or None


def extract_labeled_value(text: str, label: str) -> Optional[str]:
    lines = [line.strip() for line in (text or "").splitlines()]
    normalized_label = normalize_label_text(label)

    for index, raw_line in enumerate(lines):
        line = raw_line.strip().strip("`")
        if not line:
            continue

        normalized_line = normalize_label_text(line)
        if normalized_line == normalized_label:
            for next_line in lines[index + 1:]:
                candidate = next_line.strip().strip("`")
                if candidate:
                    return candidate

        if normalized_line.startswith(normalized_label):
            if ":" in line:
                candidate = line.split(":", 1)[1].strip().strip("`")
                if candidate:
                    return candidate
            remainder = normalized_line[len(normalized_label):].strip()
            if remainder:
                return remainder

    import re
    match = re.search(rf"{re.escape(label)}\s*:\s*([^\n\r]+)", text or "", flags=re.IGNORECASE)
    if match:
        candidate = match.group(1).strip().strip("`")
        if candidate:
            return candidate
    return None


def extract_ticket_identity(message: discord.Message) -> dict:
    combined_text = build_message_search_text(message)
    user_id = extract_labeled_value(combined_text, "User ID")
    user_name = extract_labeled_value(combined_text, "User Name")
    roblox_username = extract_labeled_value(combined_text, "Username Roblox")

    for embed in message.embeds:
        for field in embed.fields:
            normalized_field_name = normalize_label_text(field.name)
            field_value = field.value.strip()
            if not user_id and normalized_field_name == normalize_label_text("User ID"):
                user_id = field_value
            if not user_name and normalized_field_name == normalize_label_text("User Name"):
                user_name = field_value
            if not roblox_username and normalized_field_name == normalize_label_text("Username Roblox"):
                roblox_username = field_value

    if not user_id:
        import re
        match = re.search(r"\b\d{17,20}\b", combined_text)
        if match:
            user_id = match.group(0)

    normalized_user_id = None
    if user_id:
        cleaned_user_id = "".join(char for char in user_id if char.isdigit())
        if cleaned_user_id:
            normalized_user_id = int(cleaned_user_id)

    return {
        "discord_user_id": normalized_user_id,
        "discord_username": user_name.strip() if user_name else None,
        "roblox_username": sanitize_roblox_username(roblox_username),
    }


async def find_member_in_guild(bot, guild_id: int, user_id: int):
    guild = bot.get_guild(guild_id)
    if guild is None:
        return "unknown", None

    if ENABLE_MEMBERS_INTENT:
        member = guild.get_member(user_id)
        if member:
            return "found", member

    try:
        member = await guild.fetch_member(user_id)
        return "found", member
    except discord.NotFound:
        return "not_found", None
    except discord.Forbidden:
        return "unknown", None
    except discord.HTTPException:
        return "unknown", None


async def lookup_roblox_user(session: aiohttp.ClientSession, username: str) -> Optional[dict]:
    payload = {
        "usernames": [username],
        "excludeBannedUsers": True,
    }
    log_debug("lookup_roblox_user.request", username=username, url=ROBLOX_USER_LOOKUP_API)
    try:
        async with session.post(ROBLOX_USER_LOOKUP_API, json=payload) as resp:
            log_debug("lookup_roblox_user.response", username=username, status=resp.status)
            if resp.status != 200:
                return None
            data = await resp.json()
    except asyncio.TimeoutError:
        log_debug("lookup_roblox_user.timeout", username=username, timeout=HTTP_TIMEOUT_SECONDS)
        raise RuntimeError(f"Request lookup Roblox timeout setelah {HTTP_TIMEOUT_SECONDS} detik")
    except aiohttp.ClientError as e:
        log_debug("lookup_roblox_user.client_error", username=username, error=str(e))
        raise RuntimeError(f"Gagal request lookup Roblox: {e}")

    users = data.get("data") or []
    if not users:
        return None
    return users[0]


async def get_group_membership(session: aiohttp.ClientSession, group_id: str, user_id: int) -> Optional[dict]:
    headers = {"x-api-key": ROBLOX_API_KEY}
    params = {"filter": f"user == 'users/{user_id}'"}
    url = f"https://apis.roblox.com/cloud/v2/groups/{group_id}/memberships"

    log_debug("get_group_membership.request", group_id=group_id, user_id=user_id, url=url)
    try:
        async with session.get(url, headers=headers, params=params) as resp:
            log_debug("get_group_membership.response", group_id=group_id, user_id=user_id, status=resp.status)
            if resp.status != 200:
                return None
            data = await resp.json()
    except asyncio.TimeoutError:
        log_debug("get_group_membership.timeout", group_id=group_id, user_id=user_id, timeout=HTTP_TIMEOUT_SECONDS)
        raise RuntimeError(f"Request group membership timeout setelah {HTTP_TIMEOUT_SECONDS} detik")
    except aiohttp.ClientError as e:
        log_debug("get_group_membership.client_error", group_id=group_id, user_id=user_id, error=str(e))
        raise RuntimeError(f"Gagal request group membership: {e}")

    memberships = data.get("groupMemberships") or []
    if not memberships:
        return None
    return memberships[0]


def extract_gamepass_id(raw_value: Optional[str]) -> Optional[str]:
    """
    Extracts numeric Roblox Gamepass ID from a URL or plain ID string.
    Examples:
    - 'https://www.roblox.com/game-pass/123456789/Donate' -> '123456789'
    - '123456789' -> '123456789'
    """
    text = str(raw_value or "").strip()
    if not text:
        return None
    url_match = re.search(r"game-pass(?:es)?/(\d{4,20})", text, flags=re.IGNORECASE)
    if url_match:
        return url_match.group(1)
    id_param = re.search(r"[?&](?:id|gamepass_id)=(\d{4,20})", text, flags=re.IGNORECASE)
    if id_param:
        return id_param.group(1)
    plain = re.sub(r"\s+", "", text)
    if plain.isdigit() and 4 <= len(plain) <= 20:
        return plain
    return None


async def place_external_order(
    session: aiohttp.ClientSession,
    username: str,
    amount: int,
    method: Optional[str] = None,
    gamepass_id: Optional[str] = None,
    has_server_tag: bool = False,
) -> Optional[dict]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    payload = {
        "username": username,
        "amount": amount,
    }
    if method:
        payload["method"] = method
    if gamepass_id:
        payload["gamepass_id"] = str(gamepass_id)
    if has_server_tag:
        payload["has_server_tag"] = True
    log_debug("place_external_order.request", username=username, amount=amount, url=ROBLOX_EXTERNAL_ORDER_API)
    async with session.post(ROBLOX_EXTERNAL_ORDER_API, headers=headers, json=payload) as resp:
        log_debug("place_external_order.response", username=username, amount=amount, status=resp.status)
        try:
            data = await resp.json()
        except Exception:
            text = await resp.text()
            return {
                "success": False,
                "message": f"HTTP {resp.status}: {text[:300]}",
            }

    if resp.status >= 400:
        data.setdefault("success", False)
        data.setdefault("message", f"HTTP {resp.status}")
    return data


async def upload_payment_proof(
    session: aiohttp.ClientSession,
    order_number: str,
    image_url: str,
    status: Optional[str] = None,
) -> Optional[dict]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    payload = {
        "order_number": order_number,
        "image_url": image_url,
    }
    if status:
        payload["status"] = status
    log_debug(
        "upload_payment_proof.request",
        order_number=order_number,
        status=status,
        url=ROBLOX_EXTERNAL_UPLOAD_PAYMENT_API,
        image_url=image_url,
    )
    async with session.post(ROBLOX_EXTERNAL_UPLOAD_PAYMENT_API, headers=headers, json=payload) as resp:
        log_debug("upload_payment_proof.response", order_number=order_number, status=resp.status)
        try:
            data = await resp.json()
        except Exception:
            text = await resp.text()
            return {
                "success": False,
                "message": f"HTTP {resp.status}: {text[:300]}",
            }

    if resp.status >= 400:
        data.setdefault("success", False)
        data.setdefault("message", f"HTTP {resp.status}")
    return data


async def place_marketplace_order(
    session: aiohttp.ClientSession,
    merchant_code: str,
    customer_name: str,
    product_name: str,
    total_price: int,
) -> Optional[dict]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    payload = {
        "merchant_code": merchant_code,
        "customer_name": customer_name,
        "product_name": product_name,
        "total_price": total_price,
    }
    log_debug(
        "place_marketplace_order.request",
        merchant_code=merchant_code,
        customer_name=customer_name,
        product_name=product_name,
        total_price=total_price,
        url=MARKETPLACE_ORDER_API,
    )
    async with session.post(MARKETPLACE_ORDER_API, headers=headers, json=payload) as resp:
        log_debug("place_marketplace_order.response", merchant_code=merchant_code, status=resp.status)
        try:
            data = await resp.json()
        except Exception:
            text = await resp.text()
            return {
                "success": False,
                "message": f"HTTP {resp.status}: {text[:300]}",
            }

    if resp.status >= 400:
        data.setdefault("success", False)
        data.setdefault("message", f"HTTP {resp.status}")
    return data


async def upload_marketplace_payment_proof(
    session: aiohttp.ClientSession,
    order_number: str,
    image_url: str,
) -> Optional[dict]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    payload = {
        "order_number": order_number,
        "image_url": image_url,
    }
    log_debug(
        "upload_marketplace_payment_proof.request",
        order_number=order_number,
        url=MARKETPLACE_UPLOAD_PAYMENT_API,
        image_url=image_url,
    )
    async with session.post(MARKETPLACE_UPLOAD_PAYMENT_API, headers=headers, json=payload) as resp:
        log_debug("upload_marketplace_payment_proof.response", order_number=order_number, status=resp.status)
        try:
            data = await resp.json()
        except Exception:
            text = await resp.text()
            return {
                "success": False,
                "message": f"HTTP {resp.status}: {text[:300]}",
            }

    if resp.status >= 400:
        data.setdefault("success", False)
        data.setdefault("message", f"HTTP {resp.status}")
    return data


def _load_font(size, bold=False):
    candidates = (
        ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
        if bold else
        ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def generate_qris_image(payload: str, amount: int, merchant_name: str, original_amount: int = None) -> io.BytesIO:
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=2)
    qr.add_data(payload)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGBA")
    qr_size = qr_img.size[0]

    has_fee = original_amount is not None and original_amount != amount
    padding, header_h = 40, 90
    footer_h = 80 if has_fee else 60
    card_w = qr_size + padding * 2
    card_h = qr_size + padding * 2 + header_h + footer_h

    card = Image.new("RGBA", (card_w, card_h), (255, 255, 255, 255))
    draw = ImageDraw.Draw(card)

    def center_text(text, font, y, color=(15, 23, 58)):
        bbox = draw.textbbox((0, 0), text, font=font)
        x = (card_w - (bbox[2] - bbox[0])) // 2
        draw.text((x, y), text, fill=color, font=font)

    center_text(merchant_name, _load_font(22, True), 18)
    center_text(f"Payment of IDR {amount:,}".replace(",", "."), _load_font(20, True), 50, (30, 30, 30))

    qr_x, qr_y = padding, header_h + padding
    draw.rectangle([qr_x - 8, qr_y - 8, qr_x + qr_size + 8, qr_y + qr_size + 8], outline=(200, 200, 200), width=1)
    card.paste(qr_img, (qr_x, qr_y))

    footer_y = qr_y + qr_size + 14
    if has_fee:
        fee_amount = amount - original_amount
        center_text(f"Subtotal: {format_rupiah(original_amount)}  |  Biaya admin (0.7%): {format_rupiah(fee_amount)}", _load_font(12), footer_y, (100, 100, 100))
        center_text("E-Wallet transaction cannot be refunded", _load_font(13), footer_y + 18, (120, 120, 120))
        center_text("Code by MedusaBlox", _load_font(13), footer_y + 36, (120, 120, 120))
    else:
        center_text("E-Wallet transaction cannot be refunded", _load_font(14), footer_y, (120, 120, 120))
        center_text("Code by MedusaBlox", _load_font(14), footer_y + 20, (120, 120, 120))

    buf = io.BytesIO()
    card.convert("RGB").save(buf, format="PNG")
    buf.seek(0)
    return buf


def _rounded_rect(draw, xy, radius, fill, outline=None, width=1):
    x1, y1, x2, y2 = xy
    draw.rectangle([x1 + radius, y1, x2 - radius, y2], fill=fill)
    draw.rectangle([x1, y1 + radius, x2, y2 - radius], fill=fill)
    for cx, cy in [(x1, y1), (x2 - 2 * radius, y1), (x1, y2 - 2 * radius), (x2 - 2 * radius, y2 - 2 * radius)]:
        draw.ellipse([cx, cy, cx + 2 * radius, cy + 2 * radius], fill=fill)
    if outline:
        draw.arc([x1, y1, x1 + 2 * radius, y1 + 2 * radius], 180, 270, fill=outline, width=width)
        draw.arc([x2 - 2 * radius, y1, x2, y1 + 2 * radius], 270, 360, fill=outline, width=width)
        draw.arc([x1, y2 - 2 * radius, x1 + 2 * radius, y2], 90, 180, fill=outline, width=width)
        draw.arc([x2 - 2 * radius, y2 - 2 * radius, x2, y2], 0, 90, fill=outline, width=width)
        draw.line([x1 + radius, y1, x2 - radius, y1], fill=outline, width=width)
        draw.line([x1 + radius, y2, x2 - radius, y2], fill=outline, width=width)
        draw.line([x1, y1 + radius, x1, y2 - radius], fill=outline, width=width)
        draw.line([x2, y1 + radius, x2, y2 - radius], fill=outline, width=width)


def generate_leaderboard_image(players: list) -> io.BytesIO:
    rank_colors = [(212, 175, 55), (180, 180, 195), (180, 120, 60)]
    rank_labels = ["Top 1", "Top 2", "Top 3"]
    width, header, row_h, pad, gap = 480, 110, 90, 20, 10
    height = header + len(players) * (row_h + gap) + pad
    bg, card_bg, card_border = (28, 22, 17), (45, 35, 25), (80, 60, 35)
    white, grey, accent = (255, 255, 255), (160, 150, 140), (160, 100, 220)

    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    def cx(text, font, y, color):
        bbox = draw.textbbox((0, 0), text, font=font)
        draw.text(((width - (bbox[2] - bbox[0])) // 2, y), text, fill=color, font=font)

    cx("L E A D E R B O A R D", _load_font(13), 18, grey)
    cx("Top 3 Buyer Robux", _load_font(28, True), 40, white)
    cx("Ranking dihitung dari total akumulasi Robux", _load_font(13), 78, grey)
    cx("per username yang telah dibeli.", _load_font(13), 96, grey)

    for i, player in enumerate(players[:3]):
        rc = rank_colors[i]
        cy, cx1, cx2 = header + i * (row_h + gap), pad, width - pad
        _rounded_rect(draw, [cx1, cy, cx2, cy + row_h], 12, card_bg, outline=card_border, width=1)
        draw.rectangle([cx1, cy + 12, cx1 + 4, cy + row_h - 12], fill=rc)
        ax, ay = cx1 + 52, cy + row_h // 2
        draw.ellipse([ax - 24, ay - 24, ax + 24, ay + 24], fill=(60, 50, 40), outline=rc, width=2)
        ini = player["username"][0].upper()
        f20b = _load_font(20, True)
        bb = draw.textbbox((0, 0), ini, font=f20b)
        draw.text((ax - (bb[2] - bb[0]) // 2, ay - (bb[3] - bb[1]) // 2 - 2), ini, fill=rc, font=f20b)
        draw.text((cx1 + 90, cy + 18), player["username"], fill=white, font=_load_font(20, True))
        badge, bx, by = rank_labels[i], cx1 + 90, cy + 48
        bb = draw.textbbox((0, 0), badge, font=_load_font(11))
        _rounded_rect(draw, [bx, by, bx + bb[2] - bb[0] + 14, by + bb[3] - bb[1] + 6], 6, fill=(60, 45, 20))
        draw.text((bx + 7, by + 3), badge, fill=rc, font=_load_font(11))
        val = f"{player['total_robux']:,}".replace(",", ".")
        draw.text((cx2 - 120, cy + 14), "TOTAL", fill=grey, font=_load_font(11))
        f24b = _load_font(24, True)
        bb = draw.textbbox((0, 0), val, font=f24b)
        draw.text((cx2 - 10 - (bb[2] - bb[0]), cy + 28), val, fill=accent, font=f24b)
        draw.text((cx2 - 52, cy + 58), "Robux", fill=grey, font=_load_font(12))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


async def fetch_leaderboard_data(session) -> Optional[dict]:
    try:
        async with session.get(LEADERBOARD_API) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
        if not data.get("success") or not data.get("data"):
            return None
        return data
    except Exception as e:
        print(f"[Leaderboard] Fetch error: {e}")
        return None


def build_leaderboard_embed(data: dict, guild: Optional[discord.Guild] = None, bot=None) -> discord.Embed:
    guild_name = f" {guild.name}" if guild and guild.name else ""
    title = f"🏆 Top 10 Spender Leaderboard{guild_name}".strip()
    embed = discord.Embed(
        title=title,
        color=0xDE4397,
    )

    verified_badge = None
    if guild:
        for em in guild.emojis:
            if any(k in em.name.lower() for k in ["verify", "verified", "centang", "badge", "check"]):
                verified_badge = str(em)
                break
    if not verified_badge and bot:
        for em in bot.emojis:
            if any(k in em.name.lower() for k in ["verify", "verified", "centang", "badge", "check"]):
                verified_badge = str(em)
                break
    if not verified_badge:
        verified_badge = "☑️"

    players = data.get("data", [])
    entry_lines = []

    for index, player in enumerate(players):
        rank = player.get("rank", index + 1)
        if rank == 1:
            medal = "🥇"
        elif rank == 2:
            medal = "🥈"
        elif rank == 3:
            medal = "🥉"
        else:
            medal = "🏅"

        username = str(player.get("username", "")).strip()
        user_mention = None
        if guild and username:
            member = discord.utils.find(
                lambda m: m.name.lower() == username.lower()
                or m.display_name.lower() == username.lower()
                or (getattr(m, "global_name", None) and m.global_name.lower() == username.lower()),
                guild.members,
            )
            if member:
                user_mention = member.mention

        if not user_mention:
            user_mention = f"@{username}" if username else "@Unknown"

        total_nominal = player.get("total_nominal")
        if total_nominal is None:
            total_nominal = player.get("sum_nominal_transaksi", 0)
        formatted_spend = format_rupiah(int(total_nominal))

        total_transaksi = player.get("total_transaksi")
        if total_transaksi is None:
            total_transaksi = player.get("sum_total_transaksi", 0)
        formatted_order = f"{int(total_transaksi)}x"

        block = (
            f"{medal} **Top {rank}.** {user_mention} {verified_badge}\n"
            f"💵 **Total Spend:** {formatted_spend}\n"
            f"🛒 **Total Order:** {formatted_order}"
        )
        entry_lines.append(block)

    if not entry_lines:
        embed.description = "---\n\n*Belum ada data transaksi.*"
    else:
        embed.description = "---\n\n" + "\n\n".join(entry_lines)

    return embed


async def fetch_and_render_leaderboard(session) -> Optional[io.BytesIO]:
    data = await fetch_leaderboard_data(session)
    if not data:
        return None
    try:
        return generate_leaderboard_image(data["data"])
    except Exception as e:
        print(f"[Leaderboard] Render image error: {e}")
        return None


async def post_or_edit_leaderboard(bot, guild_id: int, get_leaderboard_config, set_leaderboard_config):
    lb_cfg = get_leaderboard_config(guild_id)
    if not lb_cfg:
        return
    channel = bot.get_channel(lb_cfg["channel_id"])
    if not channel:
        return
    guild = bot.get_guild(guild_id)
    data = await fetch_leaderboard_data(bot.http_session)
    if not data:
        return
    embed = build_leaderboard_embed(data, guild=guild, bot=bot)
    if lb_cfg.get("message_id"):
        try:
            msg = await channel.fetch_message(lb_cfg["message_id"])
            await msg.edit(embed=embed, attachments=[])
            print(f"[Leaderboard] Edited — guild {guild_id}")
            return
        except discord.NotFound:
            pass
        except Exception as e:
            print(f"[Leaderboard] Edit error: {e}")
    msg = await channel.send(embed=embed)
    set_leaderboard_config(guild_id, lb_cfg["channel_id"], msg.id)
    print(f"[Leaderboard] Sent new — guild {guild_id}")


def resolve_text_channel(channel: app_commands.AppCommandChannel):
    resolved = channel.resolve()
    if isinstance(resolved, discord.TextChannel):
        return resolved
    return None


async def fetch_user_commission(session: aiohttp.ClientSession, username_roblox: str) -> Optional[dict]:
    url = f"{COMMISSION_API.rstrip('/')}/{username_roblox}"
    try:
        async with session.get(url) as resp:
            if resp.status == 200:
                return await resp.json()
            try:
                data = await resp.json()
                return data
            except Exception:
                return {"success": False, "message": f"HTTP {resp.status}"}
    except Exception as e:
        log_debug("fetch_user_commission.error", error=str(e), username=username_roblox)
        return {"success": False, "message": f"Gagal menghubungi server komisi: {e}"}


def get_halloween_tier(pumpkins: int) -> tuple[str, str]:
    """Mengembalikan gelar dan deskripsi bertema Halloween berdasarkan jumlah labu."""
    if pumpkins >= 50:
        return "👑🎃 Pumpkin Monarch", "Penguasa labu tertinggi di malam Halloween!"
    elif pumpkins >= 30:
        return "🧙 Witch Sorcerer", "Ahli sihir kegelapan dengan lumbung labu melimpah!"
    elif pumpkins >= 15:
        return "🦇 Vampire Lord", "Penguasa malam yang memikat banyak pengikut!"
    elif pumpkins >= 5:
        return "🍬 Trick or Treater", "Pengumpul permen dan labu yang gigih!"
    elif pumpkins >= 1:
        return "👻 Spooky Ghost", "Jiwa penasaran yang mulai menghantui server!"
    else:
        return "🕯️ Lost Soul", "Belum mengumpulkan labu. Yuk mulai undang temanmu!"


def build_halloween_profile_embed(
    guild: discord.Guild,
    member: Union[discord.Member, discord.User],
    total_invites: int,
    active_invites: list,
    rank: Optional[int],
    total_inviters: int,
) -> discord.Embed:
    pumpkins = total_invites  # 1 invite = 1 pumpkin
    tier_title, tier_desc = get_halloween_tier(pumpkins)

    embed = discord.Embed(
        title="🎃 Profil Event Halloween 🎃",
        description=(
            f"Statistik labu Halloween untuk {member.mention}!\n"
            f"> 🎃 **1 Undangan = 1 Pumpkin**\n"
            f"> *Kumpulkan Pumpkin sebanyak-banyaknya dengan mengundang teman ke server!*"
        ),
        color=0xFF7518,
        timestamp=datetime.now(timezone.utc),
    )

    avatar_url = member.display_avatar.url if hasattr(member, "display_avatar") and member.display_avatar else None
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    embed.add_field(
        name="🎃 Perolehan Labu",
        value=f"**{pumpkins:,}** Pumpkin",
        inline=True,
    )
    embed.add_field(
        name="📨 Total Undangan",
        value=f"**{total_invites:,}** Orang",
        inline=True,
    )

    if rank and total_invites > 0:
        rank_display = f"**#{rank}** dari {total_inviters} pengundang"
    else:
        rank_display = "Belum masuk peringkat"

    embed.add_field(
        name="🏆 Peringkat Server",
        value=rank_display,
        inline=True,
    )

    embed.add_field(
        name="🎖️ Gelar Halloween",
        value=f"**{tier_title}**\n*{tier_desc}*",
        inline=False,
    )

    if active_invites:
        sorted_links = sorted(active_invites, key=lambda inv: inv.uses or 0, reverse=True)
        links_preview = []
        for inv in sorted_links[:3]:
            links_preview.append(f"• [`discord.gg/{inv.code}`]({inv.url}) — **{inv.uses or 0}** invite")
        if len(sorted_links) > 3:
            links_preview.append(f"*...dan {len(sorted_links) - 3} link lainnya*")
        embed.add_field(
            name=f"🔗 Link Undangan Aktif ({len(active_invites)})",
            value="\n".join(links_preview),
            inline=False,
        )
    else:
        embed.add_field(
            name="🔗 Link Undangan",
            value="Belum ada link undangan aktif yang dibuat. Buat invite baru untuk mulai mengumpulkan 🎃!",
            inline=False,
        )

    guild_icon = guild.icon.url if guild.icon else None
    embed.set_footer(text=f"Halloween Event • {guild.name}", icon_url=guild_icon)
    return embed


AUTODELETE_AUTOMOD_RULE_NAME = "Medusa Auto-Delete Links & Invites"

AUTODELETE_URL_REGEX = re.compile(
    r"(?i)(?:"
    r"https?://\S+"
    r"|\bwww\.[a-z0-9-]+(?:\.[a-z0-9-]+)+\b\S*"
    r"|\bdiscord\.gg(?:/\S*)?"
    r"|\b(?:discord(?:app)?\.com/invite|dsc\.gg)(?:/\S*)?"
    r"|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|gg|id|io|co|me|xyz|ly|gl|tv|be|app|link|site|online|store|shop|info|biz|dev|ai|cc|to|sh|vip)/\S*"
    r")"
)


def contains_autodelete_link(text: Optional[str]) -> bool:
    if not text:
        return False
    return bool(AUTODELETE_URL_REGEX.search(text))


def get_autodelete_whitelist_roles(guild: Optional[discord.Guild]) -> list[discord.Role]:
    if not guild:
        return []
    cfg = get_autodelete_config(guild.id)
    roles = []
    for role_id in cfg.get("whitelist_role_ids", []):
        if int(role_id) == int(guild.id):
            continue
        role = guild.get_role(role_id)
        if role:
            roles.append(role)
    return roles


def is_member_whitelisted_autodelete(
    member: Union[discord.Member, discord.User, None],
    guild: Optional[discord.Guild],
    raw_role_ids: Optional[list] = None,
) -> bool:
    if not guild or not member:
        return True
    if getattr(member, "bot", False):
        return True
    if not isinstance(member, discord.Member):
        member = guild.get_member(member.id) or member

    if isinstance(member, discord.Member):
        try:
            if member.guild_permissions.administrator:
                return True
        except Exception:
            pass

    cfg = get_autodelete_config(guild.id)
    whitelist_ids = {int(rid) for rid in (cfg.get("whitelist_role_ids") or []) if int(rid) != int(guild.id)}
    if not whitelist_ids:
        return False

    member_role_ids = set()
    for role in getattr(member, "roles", []) or []:
        if getattr(role, "id", None):
            member_role_ids.add(int(role.id))
    for rid in getattr(member, "_roles", []) or []:
        try:
            member_role_ids.add(int(rid))
        except (ValueError, TypeError):
            pass
    for rid in raw_role_ids or []:
        try:
            member_role_ids.add(int(rid))
        except (ValueError, TypeError):
            pass
    member_role_ids.discard(int(guild.id))
    return bool(member_role_ids.intersection(whitelist_ids))


def message_has_autodelete_link(message: discord.Message) -> bool:
    if contains_autodelete_link(getattr(message, "content", "")):
        return True
    for embed in getattr(message, "embeds", []) or []:
        if contains_autodelete_link(getattr(embed, "url", None)):
            return True
        if contains_autodelete_link(getattr(embed, "title", None)):
            return True
        if contains_autodelete_link(getattr(embed, "description", None)):
            return True
    for snapshot in getattr(message, "message_snapshots", []) or []:
        if contains_autodelete_link(getattr(snapshot, "content", "")):
            return True
        for embed in getattr(snapshot, "embeds", []) or []:
            if contains_autodelete_link(getattr(embed, "url", None)):
                return True
            if contains_autodelete_link(getattr(embed, "description", None)):
                return True
    return False


async def handle_autodelete_message(message: discord.Message) -> bool:
    if not message or not message.guild or not message.author or message.author.bot:
        return False

    cfg = get_autodelete_config(message.guild.id)
    if not cfg.get("enabled"):
        return False

    if is_member_whitelisted_autodelete(message.author, message.guild):
        return False

    if not message_has_autodelete_link(message):
        return False

    try:
        await message.delete()
        log_debug(
            "autodelete.deleted",
            guild=message.guild.id,
            channel=message.channel.id,
            author=message.author.id,
        )
        try:
            await message.channel.send(
                f"⚠️ {message.author.mention}, pengiriman link/URL atau `discord.gg` tidak diizinkan di server ini.",
                delete_after=5,
            )
        except Exception:
            pass
        return True
    except discord.Forbidden:
        log_debug(
            "autodelete.forbidden",
            guild=message.guild.id,
            channel=message.channel.id,
            author=message.author.id,
        )
    except discord.NotFound:
        pass
    except Exception as e:
        log_debug("autodelete.error", error=str(e))
    return False


async def handle_raw_autodelete_message_edit(bot, payload: discord.RawMessageUpdateEvent) -> bool:
    if not payload or not payload.guild_id:
        return False

    cfg = get_autodelete_config(payload.guild_id)
    if not cfg.get("enabled"):
        return False

    data = payload.data or {}
    author_data = data.get("author") or {}
    if author_data.get("bot"):
        return False

    has_link = False
    if contains_autodelete_link(data.get("content")):
        has_link = True
    if not has_link:
        for embed in data.get("embeds") or []:
            if isinstance(embed, dict):
                if (
                    contains_autodelete_link(embed.get("url"))
                    or contains_autodelete_link(embed.get("title"))
                    or contains_autodelete_link(embed.get("description"))
                ):
                    has_link = True
                    break

    if not has_link:
        return False

    guild = bot.get_guild(payload.guild_id)
    if not guild:
        return False

    author_id = author_data.get("id")
    member_data = data.get("member") or {}
    raw_roles = member_data.get("roles") or []

    member = None
    if author_id:
        try:
            uid = int(author_id)
            member = guild.get_member(uid)
            if not member:
                try:
                    member = await guild.fetch_member(uid)
                except Exception:
                    pass
        except (ValueError, TypeError):
            pass
    elif payload.cached_message and payload.cached_message.author:
        member = payload.cached_message.author

    if member and is_member_whitelisted_autodelete(member, guild, raw_role_ids=raw_roles):
        return False

    try:
        await bot.http.delete_message(payload.channel_id, payload.message_id)
        log_debug(
            "autodelete.raw_edit_deleted",
            guild=payload.guild_id,
            channel=payload.channel_id,
            message_id=payload.message_id,
        )
        channel = guild.get_channel(payload.channel_id)
        if channel and hasattr(channel, "send"):
            mention_text = f"<@{author_id}>" if author_id else "Member"
            try:
                await channel.send(
                    f"⚠️ {mention_text}, pengiriman link/URL atau `discord.gg` tidak diizinkan di server ini.",
                    delete_after=5,
                )
            except Exception:
                pass
        return True
    except (discord.Forbidden, discord.NotFound):
        pass
    except Exception as e:
        log_debug("autodelete.raw_edit_error", error=str(e))
    return False


async def sync_autodelete_automod_rule(bot, guild: discord.Guild) -> tuple[bool, str]:
    if not guild or not bot:
        return False, "Guild tidak valid."

    bot_member = guild.me or (guild.get_member(bot.user.id) if bot.user else None)
    if not bot_member or not bot_member.guild_permissions.manage_guild:
        return (
            False,
            "Bot belum memiliki izin **Manage Server** (`Kelola Server`) untuk mengaktifkan Discord AutoMod.",
        )

    cfg = get_autodelete_config(guild.id)
    enabled = bool(cfg.get("enabled", False))
    whitelist_role_ids = [
        str(rid) for rid in (cfg.get("whitelist_role_ids") or []) if int(rid) != int(guild.id)
    ][:20]
    saved_rule_id = str(cfg["automod_rule_id"]) if cfg.get("automod_rule_id") else None

    route_list = discord.http.Route(
        "GET",
        "/guilds/{guild_id}/auto-moderation/rules",
        guild_id=guild.id,
    )
    try:
        existing_rules = await bot.http.request(route_list)
    except Exception as e:
        log_debug("automod.fetch_error", guild=guild.id, error=str(e))
        return False, f"Gagal membaca AutoMod rules: {e}"

    target_rule = None
    if isinstance(existing_rules, list):
        for r in existing_rules:
            if not isinstance(r, dict):
                continue
            if saved_rule_id and str(r.get("id")) == saved_rule_id:
                target_rule = r
                break
            if r.get("name") == AUTODELETE_AUTOMOD_RULE_NAME:
                target_rule = r
                break

    payload = {
        "name": AUTODELETE_AUTOMOD_RULE_NAME,
        "event_type": 1,
        "trigger_type": 1,
        "trigger_metadata": {
            "keyword_filter": [
                "*http://*",
                "*https://*",
                "*www.*",
                "*discord.gg*",
                "*discord.com/invite*",
                "*discordapp.com/invite*",
                "*dsc.gg*",
                "*tiktok.com/*",
                "*youtu.be/*",
                "*youtube.com/*",
                "*instagram.com/*",
                "*t.me/*",
                "*bit.ly/*",
            ],
            "regex_patterns": [
                r"(?i)(https?://\S+|www\.[a-z0-9-]+(\.[a-z0-9-]+)+)",
                r"(?i)(discord\.gg(/\S*)?|(discord(app)?\.com/invite|dsc\.gg)(/\S*)?)",
                r"(?i)\b[a-z0-9-]+(\.[a-z0-9-]+)*\.(com|net|org|gg|id|io|co|me|xyz|ly|tv|be|app|link|site|store|shop)/\S+",
            ],
        },
        "actions": [
            {
                "type": 1,
                "metadata": {
                    "custom_message": "⚠️ Pengiriman link/URL atau invite Discord tidak diizinkan di server ini.",
                },
            }
        ],
        "enabled": enabled,
        "exempt_roles": whitelist_role_ids,
    }

    try:
        if target_rule:
            rule_id = target_rule["id"]
            route_patch = discord.http.Route(
                "PATCH",
                "/guilds/{guild_id}/auto-moderation/rules/{rule_id}",
                guild_id=guild.id,
                rule_id=rule_id,
            )
            updated_rule = await bot.http.request(route_patch, json=payload)
            set_autodelete_config(
                guild.id,
                enabled=enabled,
                whitelist_role_ids=cfg.get("whitelist_role_ids"),
                automod_rule_id=int(updated_rule["id"]),
            )
            return True, "Discord AutoMod Rule berhasil diperbarui."
        elif enabled:
            route_post = discord.http.Route(
                "POST",
                "/guilds/{guild_id}/auto-moderation/rules",
                guild_id=guild.id,
            )
            created_rule = await bot.http.request(route_post, json=payload)
            set_autodelete_config(
                guild.id,
                enabled=enabled,
                whitelist_role_ids=cfg.get("whitelist_role_ids"),
                automod_rule_id=int(created_rule["id"]),
            )
            return True, "Discord AutoMod Rule berhasil dibuat dan diaktifkan."
        else:
            return True, "Auto-Delete dalam keadaan nonaktif."
    except Exception as e:
        log_debug("automod.sync_error", guild=guild.id, error=str(e))
        return False, f"Gagal sinkronisasi Discord AutoMod Rule: {e}"


STICKY_ELIGIBLE_BUTTON_ID = "medusa_sticky:check_eligible"
STICKY_CALCULATE_BUTTON_ID = "medusa_sticky:calculate"
MODAL_ELIGIBLE_ID = "medusa_modal:check_eligible"
MODAL_CALCULATE_ID = "medusa_modal:calculate"

_STICKY_LOCKS: dict[int, asyncio.Lock] = {}
_STICKY_KNOWN_MESSAGE_IDS: set[int] = set()
_CHANNEL_NEEDS_STICKY_REFRESH: dict[int, bool] = {}


def _get_sticky_lock(channel_id: int) -> asyncio.Lock:
    lock = _STICKY_LOCKS.get(channel_id)
    if lock is None:
        lock = asyncio.Lock()
        _STICKY_LOCKS[channel_id] = lock
    return lock


def build_sticky_eligible_v2_payload() -> dict:
    return {
        "flags": 32768,  # IS_COMPONENTS_V2
        "components": [
            {
                "type": 17,  # Container
                "accent_color": 0x8B5CF6,
                "components": [
                    {
                        "type": 9,  # Section
                        "components": [
                            {
                                "type": 10,  # TextDisplay
                                "content": "**Cek Eligibilitas**\nMasukkan username Roblox untuk melihat status tiap grup",
                            }
                        ],
                        "accessory": {
                            "type": 2,  # Button
                            "style": 1,  # Primary (Blurple)
                            "label": "Cek Status",
                            "custom_id": STICKY_ELIGIBLE_BUTTON_ID,
                        },
                    }
                ],
            }
        ],
    }


def build_sticky_calculate_v2_payload() -> dict:
    return {
        "flags": 32768,  # IS_COMPONENTS_V2
        "components": [
            {
                "type": 17,  # Container
                "accent_color": 0x8B5CF6,
                "components": [
                    {
                        "type": 9,  # Section
                        "components": [
                            {
                                "type": 10,  # TextDisplay
                                "content": "**Kalkulator Harga**\nMasukkan nominal untuk menghitung konversi Robux atau IDR",
                            }
                        ],
                        "accessory": {
                            "type": 2,  # Button
                            "style": 1,  # Primary (Blurple)
                            "label": "Calculate",
                            "custom_id": STICKY_CALCULATE_BUTTON_ID,
                        },
                    }
                ],
            }
        ],
    }


async def delete_sticky_message_by_id(bot, channel_id: int, message_id: Optional[int]):
    if not bot or not channel_id or not message_id:
        return
    try:
        route = discord.http.Route(
            "DELETE",
            "/channels/{channel_id}/messages/{message_id}",
            channel_id=int(channel_id),
            message_id=int(message_id),
        )
        await bot.http.request(route)
    except (discord.NotFound, discord.Forbidden):
        pass
    except Exception as e:
        log_debug("sticky.delete_error", channel_id=channel_id, message_id=message_id, error=str(e))


async def send_sticky_message(bot, guild_id: int, channel_id: int, sticky_type: str) -> Optional[int]:
    if not bot or not guild_id or not channel_id:
        return None

    current_cfg = get_sticky_config(guild_id, sticky_type) or {}
    old_msg_id = current_cfg.get("message_id")
    old_channel_id = current_cfg.get("channel_id") or channel_id

    if old_msg_id:
        await delete_sticky_message_by_id(bot, old_channel_id, old_msg_id)

    if sticky_type == "eligible":
        v2_payload = build_sticky_eligible_v2_payload()
        fallback_title = "Cek Eligibilitas"
        fallback_desc = "Masukkan username Roblox untuk melihat status tiap grup"
        fallback_label = "Cek Status"
        fallback_custom_id = STICKY_ELIGIBLE_BUTTON_ID
    else:
        v2_payload = build_sticky_calculate_v2_payload()
        fallback_title = "Kalkulator Harga"
        fallback_desc = "Masukkan nominal untuk menghitung konversi Robux atau IDR"
        fallback_label = "Calculate"
        fallback_custom_id = STICKY_CALCULATE_BUTTON_ID

    route = discord.http.Route(
        "POST",
        "/channels/{channel_id}/messages",
        channel_id=int(channel_id),
    )
    new_msg_id = None
    try:
        res = await bot.http.request(route, json=v2_payload)
        if isinstance(res, dict) and res.get("id"):
            new_msg_id = int(res["id"])
    except Exception as e:
        log_debug("sticky.v2_send_error", sticky_type=sticky_type, channel_id=channel_id, error=str(e))
        try:
            fallback_payload = {
                "embeds": [
                    {
                        "title": fallback_title,
                        "description": fallback_desc,
                        "color": 0x8B5CF6,
                    }
                ],
                "components": [
                    {
                        "type": 1,
                        "components": [
                            {
                                "type": 2,
                                "style": 1,
                                "label": fallback_label,
                                "custom_id": fallback_custom_id,
                            }
                        ],
                    }
                ],
            }
            res = await bot.http.request(route, json=fallback_payload)
            if isinstance(res, dict) and res.get("id"):
                new_msg_id = int(res["id"])
        except Exception as fallback_err:
            log_debug("sticky.fallback_send_error", sticky_type=sticky_type, channel_id=channel_id, error=str(fallback_err))

    if new_msg_id:
        _STICKY_KNOWN_MESSAGE_IDS.add(new_msg_id)
        if len(_STICKY_KNOWN_MESSAGE_IDS) > 500:
            # Prevent unbounded growth
            for old_id in list(_STICKY_KNOWN_MESSAGE_IDS)[:200]:
                _STICKY_KNOWN_MESSAGE_IDS.discard(old_id)
        set_sticky_config(guild_id, sticky_type, channel_id, message_id=new_msg_id)

    return new_msg_id


async def refresh_channel_stickies(bot, guild_id: int, channel_id: int, force: bool = False):
    if not bot or not guild_id or not channel_id:
        return

    eligible_cfg = get_sticky_config(guild_id, "eligible")
    calc_cfg = get_sticky_config(guild_id, "calculate")

    has_eligible = bool(eligible_cfg and int(eligible_cfg.get("channel_id", 0)) == int(channel_id))
    has_calc = bool(calc_cfg and int(calc_cfg.get("channel_id", 0)) == int(channel_id))

    if not has_eligible and not has_calc:
        return

    if force:
        _CHANNEL_NEEDS_STICKY_REFRESH[int(channel_id)] = True
    else:
        await asyncio.sleep(0.6)

    lock = _get_sticky_lock(int(channel_id))
    async with lock:
        if not _CHANNEL_NEEDS_STICKY_REFRESH.get(int(channel_id), False):
            return
        _CHANNEL_NEEDS_STICKY_REFRESH[int(channel_id)] = False

        if has_eligible:
            await send_sticky_message(bot, guild_id, int(channel_id), "eligible")
        if has_calc:
            await send_sticky_message(bot, guild_id, int(channel_id), "calculate")


async def handle_sticky_on_message(bot, message: discord.Message):
    if not message or not message.guild or not message.channel:
        return

    # Jangan trigger refresh dari pesan yang dikirim oleh bot sendiri
    # (untuk mencegah infinite loop saat sticky message baru dikirim via HTTP).
    # Untuk hasil command / modal bot, refresh_channel_stickies dipanggil secara eksplisit.
    if getattr(message, "author", None) and getattr(message.author, "bot", False):
        return

    msg_id = getattr(message, "id", None)
    if not msg_id or msg_id in _STICKY_KNOWN_MESSAGE_IDS:
        return

    guild_id = message.guild.id
    channel_id = message.channel.id

    eligible_cfg = get_sticky_config(guild_id, "eligible")
    calc_cfg = get_sticky_config(guild_id, "calculate")

    has_eligible = bool(eligible_cfg and int(eligible_cfg.get("channel_id", 0)) == int(channel_id))
    has_calc = bool(calc_cfg and int(calc_cfg.get("channel_id", 0)) == int(channel_id))

    if not has_eligible and not has_calc:
        return

    _CHANNEL_NEEDS_STICKY_REFRESH[int(channel_id)] = True
    await refresh_channel_stickies(bot, guild_id, channel_id, force=False)


async def open_eligible_modal(bot, interaction: discord.Interaction):
    route = discord.http.Route(
        "POST",
        "/interactions/{interaction_id}/{interaction_token}/callback",
        interaction_id=interaction.id,
        interaction_token=interaction.token,
    )
    modal_payload = {
        "type": 9,  # MODAL
        "data": {
            "custom_id": MODAL_ELIGIBLE_ID,
            "title": "Cek Eligibilitas",
            "components": [
                {
                    "type": 1,  # ActionRow
                    "components": [
                        {
                            "type": 4,  # TextInput
                            "custom_id": "username_roblox",
                            "label": "Username Roblox",
                            "style": 1,  # Short
                            "placeholder": "Masukkan username Roblox kamu...",
                            "required": True,
                            "min_length": 1,
                            "max_length": 64,
                        }
                    ],
                }
            ],
        },
    }
    await bot.http.request(route, json=modal_payload)


async def open_calculate_modal(bot, interaction: discord.Interaction):
    route = discord.http.Route(
        "POST",
        "/interactions/{interaction_id}/{interaction_token}/callback",
        interaction_id=interaction.id,
        interaction_token=interaction.token,
    )
    # Primary modal payload using Discord's Label (type 18) + String Select dropdown (type 3)
    modal_v2_payload = {
        "type": 9,  # MODAL
        "data": {
            "custom_id": MODAL_CALCULATE_ID,
            "title": "Kalkulator Harga Robux & IDR",
            "components": [
                {
                    "type": 18,  # Label
                    "label": "Amount / Nominal",
                    "description": "Masukkan jumlah nominal (contoh: 500, 15000, 50k, 100rb)",
                    "component": {
                        "type": 4,  # TextInput
                        "custom_id": "amount",
                        "style": 1,  # Short
                        "placeholder": "Contoh: 500 atau 100000",
                        "required": True,
                        "min_length": 1,
                        "max_length": 32,
                    },
                },
                {
                    "type": 18,  # Label
                    "label": "Currency",
                    "description": "Pilih mata uang (Robux atau IDR)",
                    "component": {
                        "type": 3,  # StringSelect
                        "custom_id": "currency",
                        "placeholder": "Pilih Robux atau IDR...",
                        "min_values": 1,
                        "max_values": 1,
                        "required": True,
                        "options": [
                            {
                                "label": "Robux",
                                "value": "robux",
                                "description": "Hitung dari Robux ke Rupiah (IDR)",
                                "emoji": {"name": "💎"},
                                "default": True,
                            },
                            {
                                "label": "IDR",
                                "value": "idr",
                                "description": "Hitung dari Rupiah (IDR) ke Robux",
                                "emoji": {"name": "💵"},
                            },
                        ],
                    },
                },
            ],
        },
    }
    try:
        await bot.http.request(route, json=modal_v2_payload)
    except Exception as e:
        log_debug("modal.calculate_v2_fallback", error=str(e))
        fallback_modal_payload = {
            "type": 9,  # MODAL
            "data": {
                "custom_id": MODAL_CALCULATE_ID,
                "title": "Kalkulator Harga Robux & IDR",
                "components": [
                    {
                        "type": 1,
                        "components": [
                            {
                                "type": 4,
                                "custom_id": "amount",
                                "label": "Amount / Nominal",
                                "style": 1,
                                "placeholder": "Contoh: 500, 15k, atau 100000",
                                "required": True,
                                "max_length": 32,
                            }
                        ],
                    },
                    {
                        "type": 1,
                        "components": [
                            {
                                "type": 4,
                                "custom_id": "currency",
                                "label": "Currency (Robux atau IDR)",
                                "style": 1,
                                "value": "Robux",
                                "placeholder": "Ketik Robux atau IDR",
                                "required": True,
                                "max_length": 16,
                            }
                        ],
                    },
                ],
            },
        }
        await bot.http.request(route, json=fallback_modal_payload)


def extract_modal_values(interaction_data: dict) -> dict[str, str]:
    values: dict[str, str] = {}
    if not isinstance(interaction_data, dict):
        return values

    for comp in interaction_data.get("components") or []:
        if not isinstance(comp, dict):
            continue
        comp_type = comp.get("type")
        if comp_type == 18:
            # Label wrapper component
            inner = comp.get("component")
            if isinstance(inner, dict):
                cid = inner.get("custom_id")
                if not cid:
                    continue
                if "value" in inner and inner["value"] is not None:
                    values[cid] = str(inner["value"]).strip()
                elif "values" in inner and isinstance(inner["values"], list) and inner["values"]:
                    values[cid] = str(inner["values"][0]).strip()
        elif comp_type == 1:
            # Standard ActionRow
            for inner in comp.get("components") or []:
                if not isinstance(inner, dict):
                    continue
                cid = inner.get("custom_id")
                if not cid:
                    continue
                if "value" in inner and inner["value"] is not None:
                    values[cid] = str(inner["value"]).strip()
                elif "values" in inner and isinstance(inner["values"], list) and inner["values"]:
                    values[cid] = str(inner["values"][0]).strip()
    return values


def parse_calc_amount_with_currency(raw_amount: str, raw_currency: Optional[str] = None) -> Optional[tuple[str, int]]:
    cleaned_amount = (raw_amount or "").lower().strip()
    cleaned_amount = (
        cleaned_amount.replace("rp", "")
        .replace("idr", "")
        .replace("robux", "")
        .replace("r$", "")
        .replace(".", "")
        .replace(",", "")
        .replace(" ", "")
    )
    if not cleaned_amount:
        return None

    currency_norm = (raw_currency or "").lower().strip()
    if currency_norm in ("idr", "rupiah", "rp"):
        calc_mode = "idr"
    elif currency_norm in ("robux", "r$", "rbx"):
        calc_mode = "robux"
    else:
        calc_mode = None

    multiplier = 1
    if cleaned_amount.endswith("rb"):
        cleaned_amount = cleaned_amount[:-2]
        multiplier = 1000
        if calc_mode is None:
            calc_mode = "idr"
    elif cleaned_amount.endswith("k"):
        cleaned_amount = cleaned_amount[:-1]
        multiplier = 1000
        if calc_mode is None:
            calc_mode = "robux"

    if not cleaned_amount.isdigit():
        return None

    amount = int(cleaned_amount) * multiplier
    if calc_mode is None:
        calc_mode = "robux"

    return calc_mode, amount


DM_ORDER_QRIS_SELECT_ID = "medusa_dm_order:qris_select"
DM_ORDER_UPLOAD_BUTTON_ID = "medusa_dm_order:upload_payment"
MODAL_DM_PAYMENT_PREFIX = "medusa_modal:dm_payment"

_PENDING_DM_PAYMENT_UPLOADS: dict[int, dict] = {}


def set_pending_dm_payment_upload(user_id: int, session_data: dict):
    _PENDING_DM_PAYMENT_UPLOADS[int(user_id)] = session_data


def get_pending_dm_payment_upload(user_id: int) -> Optional[dict]:
    return _PENDING_DM_PAYMENT_UPLOADS.get(int(user_id))


def clear_pending_dm_payment_upload(user_id: int):
    _PENDING_DM_PAYMENT_UPLOADS.pop(int(user_id), None)


def build_dm_order_embed(
    order_data: dict,
    selected_region: Optional[str] = None,
    has_qris_image: bool = False,
    payment_uploaded: bool = False,
) -> discord.Embed:
    order_number = order_data.get("order_number", "-")
    username = order_data.get("username", "-")
    amount = order_data.get("amount", 0)
    method = order_data.get("method", "-")
    total_price = int(order_data.get("total_price", 0) or 0)
    status = "paid" if payment_uploaded else order_data.get("status", "-")
    order_url = (order_data.get("order_url") or "").strip().strip("`").strip()
    avatar_url = (order_data.get("avatar") or "").strip().strip("`").strip()

    if payment_uploaded:
        desc = "✅ **Bukti pembayaran telah berhasil diupload!** Terima kasih atas pesanan kamu."
    elif selected_region == "bank_transfer":
        desc = (
            "Silakan transfer sesuai **Total Transfer** ke salah satu rekening bank di bawah *(bebas biaya admin QRIS)*, "
            "lalu klik tombol **Upload Bukti Pembayaran** di bawah untuk mengunggah screenshot bukti transfer."
        )
    elif selected_region:
        desc = (
            "Silakan scan kode **QRIS** di bawah untuk menyelesaikan pembayaran, "
            "lalu klik tombol **Upload Bukti Pembayaran** di bawah untuk mengunggah screenshot bukti transfer."
        )
    else:
        bank_hint = (
            " atau **Transfer Bank (BCA/BRI/SeaBank)** *(bebas biaya admin QRIS)*"
            if is_bank_transfer_eligible(total_price)
            else ""
        )
        desc = (
            f"{order_data.get('message', 'External order placed successfully.')}\n\n"
            f"Silakan pilih **Metode / Region Pembayaran** (**Indonesia** / **Luar Negeri**{bank_hint}) "
            "pada dropdown di bawah."
        )

    embed = discord.Embed(
        title="✅ Order berhasil dibuat",
        description=desc,
        color=0x2ECC71 if (selected_region or payment_uploaded) else 0x1A1F5E,
    )
    embed.add_field(name="Order Number", value=f"`{order_number}`", inline=True)
    embed.add_field(name="Username", value=f"`{username}`", inline=True)
    embed.add_field(name="Amount", value=f"{amount} Robux", inline=True)
    embed.add_field(name="Method", value=str(method), inline=True)
    discount_amount = int(order_data.get("discount_amount", 0) or 0)
    base_price = int(order_data.get("base_price", 0) or 0)
    if discount_amount > 0 and base_price > total_price:
        disc_pct_str = format_discount_percent(float(order_data.get("discount_percent") or 0))
        embed.add_field(
            name=f"Total Price (Diskon {disc_pct_str}%)",
            value=f"~~{format_rupiah(base_price)}~~ **{format_rupiah(total_price)}** *(Hemat {format_rupiah(discount_amount)})*",
            inline=True,
        )
    else:
        embed.add_field(name="Total Price", value=format_rupiah(total_price), inline=True)

    if total_price > 0:
        if selected_region == "bank_transfer":
            embed.add_field(
                name="Total Transfer (Bank)",
                value=f"**{format_rupiah(total_price)}** *(Biaya Admin Rp 0)*",
                inline=True,
            )
        else:
            qris_total = calculate_qris_total_with_admin_fee(total_price)
            embed.add_field(name="QRIS Total", value=format_rupiah(qris_total), inline=True)

    if selected_region:
        if selected_region == "bank_transfer":
            region_label = "🏦 Transfer Bank"
        elif selected_region == "luar_negeri":
            region_label = "🌐 Luar Negeri"
        else:
            region_label = "🇮🇩 Indonesia"
        embed.add_field(name="Metode Bayar", value=region_label, inline=True)

    embed.add_field(name="Status", value=str(status), inline=True)

    if selected_region == "bank_transfer":
        embed.add_field(
            name="🏦 Rekening Tujuan Transfer Bank",
            value=format_bank_transfer_accounts_block(),
            inline=False,
        )

    if order_url:
        embed.add_field(name="Order URL", value=f"[Klik untuk buka order]({order_url})", inline=False)

    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    if has_qris_image:
        embed.set_image(url="attachment://order_qris.png")

    if payment_uploaded:
        embed.set_footer(text="Pembayaran telah diupload • MedusaBlox")
    elif selected_region:
        embed.set_footer(text="Klik tombol 'Upload Bukti Pembayaran' setelah selesai transfer")
    else:
        embed.set_footer(text="Pilih region pembayaran QRIS di bawah untuk menampilkan kode QRIS")

    return embed


def build_dm_order_view(
    has_foreigner: bool = True,
    selected_region: Optional[str] = None,
    show_upload_button: bool = False,
    payment_uploaded: bool = False,
    allow_bank_transfer: bool = False,
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)

    options = [
        discord.SelectOption(
            label="Indonesia",
            value="indonesia",
            emoji="🇮🇩",
            description="QRIS Domestik (BCA, ShopeePay, Dana, GoPay, OVO, dll.)",
            default=(selected_region == "indonesia"),
        ),
        discord.SelectOption(
            label="Luar Negeri",
            value="luar_negeri",
            emoji="🌐",
            description="QRIS Luar Negeri (Cross-Border)" if has_foreigner else "Belum disetup di server ini",
            default=(selected_region == "luar_negeri"),
        ),
    ]
    if allow_bank_transfer:
        options.append(
            discord.SelectOption(
                label="Transfer Bank (BCA / BRI / SeaBank)",
                value="bank_transfer",
                emoji="🏦",
                description="Khusus transaksi ≥ Rp 1.000.000 (Bebas biaya admin)",
                default=(selected_region == "bank_transfer"),
            )
        )
    select = discord.ui.Select(
        custom_id=DM_ORDER_QRIS_SELECT_ID,
        placeholder="Pilih metode / region pembayaran...",
        min_values=1,
        max_values=1,
        options=options,
        disabled=payment_uploaded,
        row=0,
    )
    view.add_item(select)

    if show_upload_button or payment_uploaded:
        btn_label = "✅ Bukti Pembayaran Terupload" if payment_uploaded else "Upload Bukti Pembayaran"
        btn_emoji = None if payment_uploaded else "📤"
        btn_style = discord.ButtonStyle.secondary if payment_uploaded else discord.ButtonStyle.success
        upload_btn = discord.ui.Button(
            label=btn_label,
            emoji=btn_emoji,
            style=btn_style,
            custom_id=DM_ORDER_UPLOAD_BUTTON_ID,
            disabled=payment_uploaded,
            row=1,
        )
        view.add_item(upload_btn)

    if selected_region == "bank_transfer" and not payment_uploaded:
        for bank_key, bank_label in (("bca", "Copy BCA"), ("bri", "Copy BRI"), ("seabank", "Copy SeaBank")):
            view.add_item(
                discord.ui.Button(
                    label=bank_label,
                    emoji="📋",
                    style=discord.ButtonStyle.secondary,
                    custom_id=f"medusa:copy_bank:{bank_key}",
                    row=2,
                )
            )

    view.stop()
    return view


def extract_dm_order_metadata_from_message(message: Optional[discord.Message]) -> dict:
    if not message:
        return {}
    session = get_dm_order_session(message.id)
    if isinstance(session, dict) and session.get("order_number"):
        return dict(session)

    meta: dict = {
        "order_number": "-",
        "username": "-",
        "amount": 0,
        "method": "-",
        "total_price": 0,
        "status": "-",
        "order_url": "",
        "avatar": "",
        "guild_id": None,
        "channel_id": None,
        "selected_region": None,
    }
    if message.embeds:
        embed = message.embeds[0]
        if embed.thumbnail and embed.thumbnail.url:
            meta["avatar"] = embed.thumbnail.url
        for field in embed.fields:
            fname = (field.name or "").strip().lower()
            fval = (field.value or "").strip()
            if fname == "order number":
                meta["order_number"] = fval.strip("`").strip()
            elif fname == "username":
                meta["username"] = fval.strip("`").strip()
            elif fname == "amount":
                digits = "".join(ch for ch in fval if ch.isdigit())
                meta["amount"] = int(digits) if digits else fval
            elif fname == "method":
                meta["method"] = fval
            elif fname == "total price":
                digits = "".join(ch for ch in fval if ch.isdigit())
                meta["total_price"] = int(digits) if digits else 0
            elif fname == "status":
                meta["status"] = fval
            elif fname == "order url":
                m = re.search(r"\((https?://[^\s)]+)\)", fval)
                meta["order_url"] = m.group(1) if m else fval
            elif fname == "region qris":
                meta["selected_region"] = "luar_negeri" if "luar negeri" in fval.lower() else "indonesia"

    # Fallback guild_id from config if not in session
    if not meta.get("guild_id"):
        all_cfg = load_config()
        for gk, gval in all_cfg.items():
            if not str(gk).startswith("__") and isinstance(gval, dict) and gval.get("static_qris"):
                try:
                    meta["guild_id"] = int(gk)
                    break
                except (ValueError, TypeError):
                    pass
    return meta


async def open_dm_payment_modal(
    bot,
    interaction: discord.Interaction,
    dm_message_id: int,
    order_number: str,
) -> bool:
    route = discord.http.Route(
        "POST",
        "/interactions/{interaction_id}/{interaction_token}/callback",
        interaction_id=interaction.id,
        interaction_token=interaction.token,
    )
    modal_payload = {
        "type": 9,  # MODAL
        "data": {
            "custom_id": f"{MODAL_DM_PAYMENT_PREFIX}:{dm_message_id}",
            "title": f"Upload Bukti — {order_number}"[:45],
            "components": [
                {
                    "type": 18,  # Label
                    "label": "Bukti Pembayaran (Gambar)",
                    "description": f"Pilih gambar screenshot bukti pembayaran untuk order {order_number}",
                    "component": {
                        "type": 19,  # FileUpload
                        "custom_id": "payment_image",
                        "min_values": 1,
                        "max_values": 1,
                        "required": True,
                    },
                }
            ],
        },
    }
    try:
        await bot.http.request(route, json=modal_payload)
        return True
    except Exception as e:
        log_debug("modal.dm_payment_fileupload_fallback", error=str(e), order_number=order_number)
        return False


def extract_modal_attachment(interaction_data: dict) -> Optional[dict]:
    if not isinstance(interaction_data, dict):
        return None
    resolved = interaction_data.get("resolved")
    if not isinstance(resolved, dict):
        return None
    attachments = resolved.get("attachments")
    if not isinstance(attachments, dict) or not attachments:
        return None

    # Check if component specifies attachment id
    for comp in interaction_data.get("components") or []:
        if not isinstance(comp, dict):
            continue
        inner = comp.get("component") if comp.get("type") == 18 else None
        if isinstance(inner, dict) and inner.get("type") == 19:
            vals = inner.get("values") or []
            for att_id in vals:
                att_obj = attachments.get(str(att_id))
                if isinstance(att_obj, dict) and (att_obj.get("url") or att_obj.get("proxy_url")):
                    return att_obj

    # Fallback: return first attachment in resolved.attachments
    for att_obj in attachments.values():
        if isinstance(att_obj, dict) and (att_obj.get("url") or att_obj.get("proxy_url")):
            return att_obj
    return None


async def process_dm_order_payment_upload(
    bot,
    user: Union[discord.User, discord.Member],
    session_meta: dict,
    image_url: str,
    dm_message_id: Optional[int] = None,
    dm_channel_id: Optional[int] = None,
) -> tuple[bool, str, Optional[discord.Embed]]:
    order_number = (session_meta.get("order_number") or "").strip()
    if not order_number or order_number == "-":
        return False, "Order number tidak ditemukan pada pesan ini.", None

    try:
        upload_response = await upload_payment_proof(
            bot.http_session,
            order_number,
            image_url,
            status="paid",
        )
    except Exception as e:
        return False, f"Gagal upload payment proof: {e}", None

    if not upload_response or not upload_response.get("success"):
        error_message = (
            upload_response["message"]
            if upload_response and upload_response.get("message")
            else "Gagal upload payment proof."
        )
        return False, error_message, None

    clear_pending_dm_payment_upload(user.id)

    upload_data = upload_response.get("data") or {}
    resolved_order_num = upload_data.get("order_number", order_number)
    resolved_status = upload_data.get("status", "paid")

    dm_confirm_embed = discord.Embed(
        title="✅ Payment berhasil diupload",
        description=upload_response.get("message", "Payment uploaded successfully."),
        color=0x2ECC71,
    )
    dm_confirm_embed.add_field(name="Order Number", value=resolved_order_num, inline=True)
    dm_confirm_embed.add_field(name="Status", value=resolved_status, inline=True)
    dm_confirm_embed.add_field(name="Image URL", value=f"[Klik untuk buka bukti bayar]({image_url})", inline=False)
    dm_confirm_embed.set_image(url=image_url)

    # Update original DM order message button to disabled
    target_dm_msg_id = dm_message_id or session_meta.get("dm_message_id")
    target_dm_ch_id = dm_channel_id or session_meta.get("dm_channel_id")
    if target_dm_msg_id:
        session_meta["status"] = resolved_status
        session_meta["payment_uploaded"] = True
        save_dm_order_session(int(target_dm_msg_id), session_meta)
        try:
            dm_ch = bot.get_channel(int(target_dm_ch_id)) if target_dm_ch_id else user.dm_channel
            if not dm_ch:
                dm_ch = await user.create_dm()
            if dm_ch:
                orig_msg = await dm_ch.fetch_message(int(target_dm_msg_id))
                guild_cfg = get_guild_config(int(session_meta["guild_id"])) if session_meta.get("guild_id") else None
                has_foreigner = bool(guild_cfg and guild_cfg.get("foreigner_static_qris"))
                updated_view = build_dm_order_view(
                    has_foreigner=has_foreigner,
                    selected_region=session_meta.get("selected_region"),
                    show_upload_button=True,
                    payment_uploaded=True,
                    allow_bank_transfer=is_bank_transfer_eligible(int(session_meta.get("total_price", 0) or 0)),
                )
                await orig_msg.edit(view=updated_view)
        except Exception as e:
            log_debug("dm_order.edit_after_payment_error", error=str(e))

    # Send notification to original server channel where /dm-order was invoked
    origin_channel_id = session_meta.get("channel_id")
    if origin_channel_id:
        try:
            origin_ch = bot.get_channel(int(origin_channel_id))
            if not origin_ch:
                origin_ch = await bot.fetch_channel(int(origin_channel_id))
            if origin_ch and hasattr(origin_ch, "send"):
                ch_embed = discord.Embed(
                    title="✅ Payment DM Order Berhasil Diupload",
                    description=(
                        f"Bukti pembayaran dari {user.mention} (`{user.name}`) telah berhasil diupload.\n"
                        f"{upload_response.get('message', '')}"
                    ).strip(),
                    color=0x2ECC71,
                )
                ch_embed.add_field(name="Order Number", value=resolved_order_num, inline=True)
                ch_embed.add_field(name="Member", value=f"{user.mention} (`{user.id}`)", inline=True)
                if session_meta.get("username"):
                    ch_embed.add_field(name="Username Roblox", value=str(session_meta["username"]), inline=True)
                if session_meta.get("amount"):
                    ch_embed.add_field(name="Amount", value=f"{session_meta['amount']} Robux", inline=True)
                ch_embed.add_field(name="Status", value=resolved_status, inline=True)
                ch_embed.add_field(
                    name="Image URL",
                    value=f"[Klik untuk buka bukti bayar]({image_url})",
                    inline=False,
                )
                ch_embed.set_image(url=image_url)
                await origin_ch.send(embed=ch_embed)
        except Exception as e:
            log_debug("dm_order.notify_channel_error", channel_id=origin_channel_id, error=str(e))

    return True, "OK", dm_confirm_embed


async def handle_dm_payment_message(bot, message: discord.Message) -> bool:
    if not message or message.guild is not None or not message.author or message.author.bot:
        return False

    image_url = get_message_image_url(message)
    if not image_url:
        return False

    session_meta = get_pending_dm_payment_upload(message.author.id)
    if not session_meta and message.reference and message.reference.message_id:
        session_meta = get_dm_order_session(message.reference.message_id)
        if session_meta:
            session_meta = dict(session_meta)
            session_meta["dm_message_id"] = message.reference.message_id
            session_meta["dm_channel_id"] = message.channel.id

    if not session_meta:
        return False

    ok, err_msg, confirm_embed = await process_dm_order_payment_upload(
        bot,
        user=message.author,
        session_meta=session_meta,
        image_url=image_url,
        dm_message_id=session_meta.get("dm_message_id"),
        dm_channel_id=message.channel.id,
    )
    if not ok:
        await message.reply(f"❌ {err_msg}")
        return True

    await message.reply(embed=confirm_embed)
    return True
