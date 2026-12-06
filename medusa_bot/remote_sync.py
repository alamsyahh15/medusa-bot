import asyncio
import json
import os
import time
from typing import Optional

import aiohttp
import discord

from .config import (
    DISCORD_BOT_API_KEY,
    MEDUSABLOX_CONFIG_API_URL,
    apply_remote_config_payload,
    load_config,
    load_merchant_config,
    register_sync_callback,
)
from .stock import STOCK_INFO_FILE, apply_remote_stock_info

_CURRENT_CONFIG_VERSION: Optional[str] = None
_LIMITED_ITEMS_CACHE: list[dict] = []
_LIMITED_ITEMS_CACHE_TS: float = 0.0
_LIMITED_ITEMS_TTL_SECONDS: float = 60.0


def _stringify_snowflakes(obj):
    if isinstance(obj, dict):
        return {str(k): _stringify_snowflakes(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_stringify_snowflakes(item) for item in obj]
    if isinstance(obj, int) and not isinstance(obj, bool) and obj >= 10**14:
        return str(obj)
    return obj


def _read_optional_json_file(paths: list[Optional[str]]):
    for p in paths:
        if p and os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                continue
    return None


async def bootstrap_local_config_to_remote(session: Optional[aiohttp.ClientSession]) -> bool:
    """
    Non-destructive startup bootstrap: pushes existing VPS local JSON configs
    (config.json, merchant_config.json, stock_info.json, community/reseller groups)
    to fill any empty fields on MedusaBlox Dashboard before pulling remote config.
    """
    if not is_remote_sync_enabled() or session is None:
        return False

    payload = {}

    local_cfg = load_config()
    guild_entries = {
        str(k): _stringify_snowflakes(v)
        for k, v in local_cfg.items()
        if not str(k).startswith("__") and isinstance(v, dict)
    }
    if guild_entries:
        payload["config_json"] = guild_entries

    local_merchants = load_merchant_config()
    if isinstance(local_merchants, dict) and local_merchants:
        payload["merchant_config_json"] = local_merchants

    if os.path.exists(STOCK_INFO_FILE):
        stock_data = _read_optional_json_file([STOCK_INFO_FILE])
        if isinstance(stock_data, dict):
            payload["stock_info_json"] = _stringify_snowflakes(stock_data)

    community_groups = _read_optional_json_file([
        os.getenv("COMMUNITY_GROUPS_FILE"),
        os.getenv("ROBLOX_GROUPS_FILE"),
        "community_groups.json",
        "roblox_groups.json",
    ])
    if isinstance(community_groups, list) and community_groups:
        payload["community_groups_json"] = community_groups

    reseller_groups = _read_optional_json_file([
        os.getenv("RESELLER_GROUPS_FILE"),
        "reseller_groups.json",
    ])
    if isinstance(reseller_groups, list) and reseller_groups:
        payload["reseller_groups_json"] = reseller_groups

    if not payload:
        return False

    url = f"{MEDUSABLOX_CONFIG_API_URL}/bootstrap"
    try:
        async with session.post(
            url,
            headers=_auth_headers({"Content-Type": "application/json"}),
            json=payload,
        ) as resp:
            if resp.status == 200:
                body = await resp.json()
                data = body.get("data") if isinstance(body, dict) else {}
                if isinstance(data, dict) and data.get("changed"):
                    print(
                        f"🚀 Bootstrap VPS JSON -> MedusaBlox selesai "
                        f"(guilds={data.get('bootstrapped_guilds', 0)}, products={data.get('bootstrapped_products', 0)})"
                    )
                return True
            print(f"⚠️ Bootstrap local JSON HTTP {resp.status}")
            return False
    except Exception as e:
        print(f"⚠️ Bootstrap local JSON skipped: {e}")
        return False


def is_remote_sync_enabled() -> bool:
    return bool(MEDUSABLOX_CONFIG_API_URL and DISCORD_BOT_API_KEY)


def _auth_headers(extra: Optional[dict] = None) -> dict:
    headers = {
        "X-Bot-Api-Key": DISCORD_BOT_API_KEY,
        "Accept": "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


async def pull_remote_config(session: Optional[aiohttp.ClientSession], force: bool = False) -> bool:
    """
    Pulls latest bot configuration from MedusaBlox Laravel Control Plane.
    Uses If-None-Match ETag so unchanged polls return 304 Not Modified with zero payload.
    """
    global _CURRENT_CONFIG_VERSION

    if not is_remote_sync_enabled() or session is None:
        return False

    headers = _auth_headers()
    if _CURRENT_CONFIG_VERSION and not force:
        headers["If-None-Match"] = f'"{_CURRENT_CONFIG_VERSION}"'

    url = f"{MEDUSABLOX_CONFIG_API_URL}/config"
    try:
        async with session.get(url, headers=headers) as resp:
            if resp.status == 304:
                return False
            if resp.status != 200:
                print(f"⚠️ Remote config sync HTTP {resp.status}")
                return False

            body = await resp.json()
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, dict):
                return False

            stock_info = apply_remote_config_payload(data)
            if isinstance(stock_info, dict) and (
                stock_info.get("last_updated")
                or stock_info.get("gamepass")
                or stock_info.get("group_payout")
                or stock_info.get("via_username")
                or stock_info.get("embed_channel_id")
            ):
                apply_remote_stock_info(stock_info)

            new_version = str(data.get("version") or resp.headers.get("X-Config-Version") or "")
            if new_version:
                _CURRENT_CONFIG_VERSION = new_version
            print(f"🔄 Remote config synced (v{_CURRENT_CONFIG_VERSION or '?'})")
            return True
    except Exception as e:
        print(f"⚠️ Remote config sync skipped (fallback local active): {e}")
        return False


async def send_heartbeat(bot: discord.Client) -> bool:
    """
    Pushes live guilds, text channels, and roles to MedusaBlox Dashboard for automatic UI dropdowns.
    """
    if not is_remote_sync_enabled() or not getattr(bot, "http_session", None):
        return False

    guilds_payload = []
    for guild in bot.guilds:
        channels = []
        for ch in sorted(guild.text_channels, key=lambda c: (c.category.position if c.category else -1, c.position)):
            channels.append({
                "id": str(ch.id),
                "name": ch.name,
                "category": ch.category.name if ch.category else None,
            })

        categories = []
        for cat in sorted(guild.categories, key=lambda c: c.position):
            categories.append({
                "id": str(cat.id),
                "name": cat.name,
            })

        roles = []
        for role in sorted(guild.roles, key=lambda r: r.position, reverse=True):
            if role.is_default() or role.managed:
                continue
            roles.append({
                "id": str(role.id),
                "name": role.name,
                "color": str(role.color) if role.color else None,
            })

        guilds_payload.append({
            "guild_id": str(guild.id),
            "guild_name": guild.name,
            "guild_icon_url": str(guild.icon.url) if guild.icon else None,
            "member_count": int(guild.member_count or 0),
            "channels": channels,
            "categories": categories,
            "roles": roles,
        })

    url = f"{MEDUSABLOX_CONFIG_API_URL}/heartbeat"
    try:
        async with bot.http_session.post(
            url,
            headers=_auth_headers({"Content-Type": "application/json"}),
            json={"guilds": guilds_payload},
        ) as resp:
            if resp.status == 200:
                return True
            print(f"⚠️ Heartbeat HTTP {resp.status}")
            return False
    except Exception as e:
        print(f"⚠️ Heartbeat skipped: {e}")
        return False


async def _push_sync_from_bot(
    session: Optional[aiohttp.ClientSession],
    scope: str,
    data: dict,
    guild_id: Optional[int] = None,
):
    global _CURRENT_CONFIG_VERSION

    if not is_remote_sync_enabled() or session is None:
        return

    payload = {"scope": scope, "data": data}
    if guild_id is not None:
        payload["guild_id"] = str(guild_id)

    url = f"{MEDUSABLOX_CONFIG_API_URL}/sync-from-bot"
    try:
        async with session.post(
            url,
            headers=_auth_headers({"Content-Type": "application/json"}),
            json=payload,
        ) as resp:
            if resp.status == 200:
                body = await resp.json()
                new_ver = (body.get("data") or {}).get("config_version") if isinstance(body, dict) else None
                if new_ver:
                    _CURRENT_CONFIG_VERSION = str(new_ver)
    except Exception as e:
        print(f"⚠️ 2-way sync push skipped ({scope}): {e}")


def attach_remote_sync(bot: discord.Client):
    """
    Registers a non-blocking asyncio callback so any config change done via Discord slash commands
    is automatically pushed to MedusaBlox Control Plane.
    """
    if not is_remote_sync_enabled():
        register_sync_callback(None)
        return

    def _schedule_push(scope: str, data: dict, guild_id: Optional[int] = None):
        session = getattr(bot, "http_session", None)
        if session is None or session.closed:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_push_sync_from_bot(session, scope, data, guild_id))
        except RuntimeError:
            pass

    register_sync_callback(_schedule_push)


async def push_ticket_summary(session: Optional[aiohttp.ClientSession], payload: dict) -> bool:
    """
    Fire-and-forget 1x audit push when a ticket is closed or escalated to admin.
    Zero real-time write load on Laravel/PostgreSQL during active customer chat.
    """
    if not is_remote_sync_enabled() or session is None or session.closed:
        return False

    url = f"{MEDUSABLOX_CONFIG_API_URL}/ticket-summary"
    try:
        async with session.post(
            url,
            headers=_auth_headers({"Content-Type": "application/json"}),
            json=payload,
        ) as resp:
            return resp.status == 200
    except Exception as e:
        print(f"⚠️ Ticket summary push skipped: {e}")
        return False


async def fetch_in_stock_limited_items(
    session: Optional[aiohttp.ClientSession],
    force: bool = False,
) -> tuple[bool, list[dict]]:
    """
    Fetches currently in-stock Limited Items from MedusaBlox Control Plane with a 60s in-memory cache.
    Returns (ok, items) where items contain only customer-safe fields (item_name, roblox_asset_id, sell_price, status).
    """
    global _LIMITED_ITEMS_CACHE, _LIMITED_ITEMS_CACHE_TS

    now = time.monotonic()
    if not force and _LIMITED_ITEMS_CACHE_TS > 0 and (now - _LIMITED_ITEMS_CACHE_TS) < _LIMITED_ITEMS_TTL_SECONDS:
        return True, list(_LIMITED_ITEMS_CACHE)

    if not is_remote_sync_enabled() or session is None or session.closed:
        return (len(_LIMITED_ITEMS_CACHE) > 0), list(_LIMITED_ITEMS_CACHE)

    url = f"{MEDUSABLOX_CONFIG_API_URL}/limited-items"
    try:
        async with session.get(url, headers=_auth_headers()) as resp:
            if resp.status != 200:
                print(f"⚠️ Fetch limited-items HTTP {resp.status}")
                return False, list(_LIMITED_ITEMS_CACHE)
            body = await resp.json()
            items = ((body.get("data") or {}).get("items") or []) if isinstance(body, dict) else []
            if isinstance(items, list):
                _LIMITED_ITEMS_CACHE = items
                _LIMITED_ITEMS_CACHE_TS = now
                return True, list(items)
            return False, list(_LIMITED_ITEMS_CACHE)
    except Exception as e:
        print(f"⚠️ Fetch limited-items skipped: {e}")
        return False, list(_LIMITED_ITEMS_CACHE)


async def mark_web_order_done(
    session: Optional[aiohttp.ClientSession],
    order_number: str,
) -> tuple[bool, str]:
    """
    Marks an order as 'done' on MedusaBlox Laravel when Admin clicks 'Selesai Pesanan'
    in a Discord ticket, without duplicating payment proof attachments.
    """
    clean_num = (order_number or "").strip()
    if not clean_num or clean_num == "-":
        return False, "Order number kosong."
    if not is_remote_sync_enabled() or session is None or session.closed:
        return False, "Remote sync MedusaBlox belum aktif."

    url = f"{MEDUSABLOX_CONFIG_API_URL}/complete-order"
    try:
        async with session.post(
            url,
            headers=_auth_headers({"Content-Type": "application/json"}),
            json={"order_number": clean_num},
        ) as resp:
            try:
                body = await resp.json()
            except Exception:
                body = {}
            if resp.status == 200 and not body.get("error"):
                return True, f"Order `{clean_num}` di web berhasil diupdate ke `done`."
            msg = body.get("message") if isinstance(body, dict) else f"HTTP {resp.status}"
            return False, f"Gagal update status web ({msg})."
    except Exception as e:
        return False, f"Error koneksi ke web: {e}"
