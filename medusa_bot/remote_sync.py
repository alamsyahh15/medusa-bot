import asyncio
from typing import Optional

import aiohttp
import discord

from .config import (
    DISCORD_BOT_API_KEY,
    MEDUSABLOX_CONFIG_API_URL,
    apply_remote_config_payload,
    register_sync_callback,
)
from .stock import apply_remote_stock_info

_CURRENT_CONFIG_VERSION: Optional[str] = None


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
