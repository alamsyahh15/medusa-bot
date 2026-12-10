import asyncio
import time
from datetime import datetime, timezone
from typing import Optional

import discord

from .config import get_server_tag_config

# In-memory short TTL cache for REST GET /users/{id} primary_guild checks
# Key: (guild_id, user_id) -> (has_tag: bool, tag_text: Optional[str], fetched_at: float)
_TAG_CACHE: dict[tuple[int, int], tuple[bool, Optional[str], float]] = {}
_TAG_CACHE_TTL_SECONDS = 90.0

# Activity sync throttle: (guild_id, user_id) -> last_synced_ts
_ACTIVITY_SYNC_THROTTLE: dict[tuple[int, int], float] = {}
_ACTIVITY_SYNC_INTERVAL_SECONDS = 300.0  # 5 minutes

# Recently seen member IDs per guild so background sweep can also revoke tags
# even when Server Members Intent is disabled
_RECENT_TAG_CANDIDATES: dict[int, set[int]] = {}
_MAX_CANDIDATES_PER_GUILD = 2000


def _is_guild_owner(guild: Optional[discord.Guild], user_id: Optional[int]) -> bool:
    if not guild or user_id is None:
        return False
    owner_id = getattr(guild, "owner_id", None)
    if owner_id is None:
        return False
    try:
        return int(owner_id) == int(user_id)
    except (TypeError, ValueError):
        return False


def _extract_primary_guild_from_obj(user: object) -> Optional[tuple[Optional[int], bool, Optional[str]]]:
    """
    Reads discord.py >= 2.6 native PrimaryGuild attribute ONLY when it contains an active
    positive guild identity.
    Discord Gateway payloads (especially MESSAGE_CREATE) often omit `primary_guild`, which
    discord.py materializes as `PrimaryGuild(id=None, identity_enabled=False)`. Returning None
    for empty/disabled Gateway objects forces an authoritative REST check instead of falsely
    revoking roles!
    """
    pg = getattr(user, "primary_guild", None)
    if pg is None:
        return None
    pg_id = getattr(pg, "id", None)
    pg_enabled = getattr(pg, "identity_enabled", None)
    pg_tag = getattr(pg, "tag", None)
    if pg_id is None or not bool(pg_enabled):
        return None
    try:
        guild_id_int = int(pg_id)
    except (TypeError, ValueError):
        return None
    return guild_id_int, True, (str(pg_tag) if pg_tag else None)


def _parse_primary_guild_raw(raw_user: dict) -> tuple[Optional[int], bool, Optional[str]]:
    pg = raw_user.get("primary_guild") or raw_user.get("clan")
    if not isinstance(pg, dict):
        return None, False, None
    raw_gid = pg.get("identity_guild_id")
    enabled = bool(pg.get("identity_enabled"))
    tag = str(pg.get("tag") or "").strip() or None
    try:
        gid_int = int(raw_gid) if raw_gid is not None and str(raw_gid).isdigit() else None
    except (TypeError, ValueError):
        gid_int = None
    return gid_int, enabled, tag


def resolve_server_tag_role(guild: Optional[discord.Guild]) -> Optional[discord.Role]:
    if not guild:
        return None
    cfg = get_server_tag_config(guild.id)
    role_id = cfg.get("role_id")
    if role_id:
        role = guild.get_role(int(role_id))
        if role:
            return role
    target_name = str(cfg.get("role_name") or "Anak Medusa").strip().lower()
    for role in guild.roles:
        if role.name.strip().lower() == target_name:
            return role
    return None


async def check_member_has_server_tag(
    bot,
    guild: Optional[discord.Guild],
    user_or_member: object,
    *,
    force_rest: bool = False,
) -> tuple[Optional[bool], Optional[str]]:
    """
    Checks whether a Discord user is actively displaying `guild`'s Server Tag (e.g. MDS).
    Validation is strictly anti-spoof:
      identity_enabled == True AND identity_guild_id == guild.id.
    Uses native discord.py 2.6+ `.primary_guild` when present, with REST `GET /users/{id}`
    fallback so it works reliably on any discord.py version and without Server Members Intent.
    Returns (has_tag: Optional[bool], tag_text: Optional[str]).
    """
    if not guild or not user_or_member:
        return None, None
    user_id = getattr(user_or_member, "id", None)
    if not user_id:
        return None, None

    cache_key = (int(guild.id), int(user_id))
    now = time.monotonic()

    if not force_rest:
        cached = _TAG_CACHE.get(cache_key)
        if cached and (now - cached[2]) < _TAG_CACHE_TTL_SECONDS:
            return cached[0], cached[1]

        native = _extract_primary_guild_from_obj(user_or_member)
        if native is not None:
            pg_gid, pg_enabled, pg_tag = native
            has_tag = bool(pg_enabled and pg_gid is not None and int(pg_gid) == int(guild.id))
            _TAG_CACHE[cache_key] = (has_tag, pg_tag, now)
            return has_tag, pg_tag

    # Fallback / authoritative REST check via bot.http.get_user
    http = getattr(bot, "http", None)
    if http is None:
        return None, None

    try:
        raw_user = await http.get_user(int(user_id))
        if not isinstance(raw_user, dict):
            return None, None
        pg_gid, pg_enabled, pg_tag = _parse_primary_guild_raw(raw_user)
        has_tag = bool(pg_enabled and pg_gid is not None and int(pg_gid) == int(guild.id))
        _TAG_CACHE[cache_key] = (has_tag, pg_tag, now)
        return has_tag, pg_tag
    except Exception as e:
        print(f"⚠️ [ServerTag] REST get_user failed uid={user_id}: {e}")
        return None, None


async def _send_server_tag_log(
    guild: discord.Guild,
    member_or_id: object,
    role: discord.Role,
    *,
    action: str,
    tag_text: Optional[str],
    source: str,
    member_label: Optional[str] = None,
) -> None:
    cfg = get_server_tag_config(guild.id)
    log_channel_id = cfg.get("log_channel_id")
    if not log_channel_id:
        return
    ch = guild.get_channel(int(log_channel_id))
    if not isinstance(ch, discord.TextChannel):
        return
    is_added = action == "added"
    if isinstance(member_or_id, int):
        mention = f"<@{member_or_id}>"
        label = member_label or str(member_or_id)
    else:
        mention = getattr(member_or_id, "mention", f"<@{getattr(member_or_id, 'id', 0)}>")
        label = member_label or str(member_or_id)
    embed = discord.Embed(
        title="🏷️ Role Server Tag Diberikan" if is_added else "🏷️ Role Server Tag Dicabut",
        description=(
            f"{mention} (`{label}`) memasang Server Tag **`{tag_text or 'MDS'}`** dan otomatis mendapat role {role.mention}! 🎉"
            if is_added
            else f"{mention} (`{label}`) melepas Server Tag server ini sehingga role {role.mention} otomatis dicabut."
        ),
        color=0x2ECC71 if is_added else 0xF59E0B,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_footer(text=f"Source: {source} • MedusaBlox Server Tag")
    try:
        await ch.send(embed=embed)
    except Exception:
        pass


async def sync_member_server_tag_role(
    bot,
    member: discord.Member,
    *,
    force_rest: bool = False,
    source: str = "auto",
) -> tuple[Optional[bool], str]:
    """
    Syncs the configured Server Tag role (default: 'Anak Medusa') for `member`.
    Returns (has_tag, status_message).
    """
    if not member or member.bot or not member.guild:
        return None, "Bukan member valid."

    guild = member.guild
    cfg = get_server_tag_config(guild.id)
    if not cfg.get("enabled", True):
        return None, "Fitur Auto-Role Server Tag sedang nonaktif di server ini."

    role = resolve_server_tag_role(guild)
    has_tag, tag_text = await check_member_has_server_tag(bot, guild, member, force_rest=force_rest)
    if has_tag is None:
        return None, "Gagal mengecek status Server Tag sementara."

    # Server Owner is excluded from auto-role add/remove (still gets accurate has_tag for discounts)
    if _is_guild_owner(guild, member.id):
        if has_tag:
            return True, f"Server Tag aktif (`{tag_text or 'MDS'}`) — Server Owner dikecualikan dari auto-role."
        return False, "Server Owner dikecualikan dari auto-role."

    if role is None:
        return has_tag, f"Role `{cfg.get('role_name') or 'Anak Medusa'}` tidak ditemukan di server."

    # Track active holder so periodic sweep can revoke even without Members Intent
    bucket = _RECENT_TAG_CANDIDATES.setdefault(guild.id, set())
    if has_tag or role in member.roles:
        if len(bucket) < _MAX_CANDIDATES_PER_GUILD:
            bucket.add(member.id)

    has_role = role in member.roles
    # Double-verify via authoritative REST before revoking an existing role to prevent false removals
    if not has_tag and has_role and not force_rest:
        recheck_tag, recheck_text = await check_member_has_server_tag(bot, guild, member, force_rest=True)
        if recheck_tag is None:
            return None, "Gagal memverifikasi ulang status Server Tag sementara."
        has_tag, tag_text = recheck_tag, recheck_text
    if has_tag and not has_role:
        try:
            await member.add_roles(role, reason=f"Memasang Server Tag {tag_text or guild.name} ({source})")
            print(f"🏷️ [ServerTag] +role '{role.name}' -> {member} ({member.id}) guild={guild.id} source={source}")
            await _send_server_tag_log(guild, member, role, action="added", tag_text=tag_text, source=source)
            return True, f"Role **{role.name}** berhasil diberikan!"
        except discord.Forbidden:
            print(
                f"⚠️ [ServerTag] Forbidden adding role '{role.name}' in guild={guild.id} "
                "(pastikan role Bot berada di ATAS role 'Anak Medusa' dan punya izin Manage Roles)"
            )
            return True, f"Bot tidak punya izin/posisi role di atas **{role.name}**."
        except Exception as e:
            return True, f"Gagal memberi role **{role.name}**: {e}"

    if not has_tag and has_role:
        try:
            await member.remove_roles(role, reason=f"Melepas Server Tag {guild.name} ({source})")
            print(f"🏷️ [ServerTag] -role '{role.name}' <- {member} ({member.id}) guild={guild.id} source={source}")
            await _send_server_tag_log(guild, member, role, action="removed", tag_text=tag_text, source=source)
            bucket.discard(member.id)
            return False, f"Server Tag tidak aktif — role **{role.name}** dicabut."
        except discord.Forbidden:
            print(f"⚠️ [ServerTag] Forbidden removing role '{role.name}' in guild={guild.id}")
            return False, f"Bot tidak punya izin mencabut role **{role.name}**."
        except Exception as e:
            return False, f"Gagal mencabut role **{role.name}**: {e}"

    if has_tag:
        return True, f"Server Tag aktif (`{tag_text or 'MDS'}`) & role **{role.name}** sudah terpasang."
    return False, f"Belum memakai Server Tag **{guild.name}**."


def schedule_member_tag_sync_on_activity(bot, member: object, source: str = "activity") -> None:
    """
    Non-blocking throttled sync when a member chats or interacts in the guild.
    Ensures auto-role works smoothly even when Server Members Intent is disabled.
    """
    if not isinstance(member, discord.Member) or member.bot or not member.guild:
        return
    if _is_guild_owner(member.guild, member.id):
        return
    cfg = get_server_tag_config(member.guild.id)
    if not cfg.get("enabled", True):
        return
    if resolve_server_tag_role(member.guild) is None:
        return

    key = (member.guild.id, member.id)
    now = time.monotonic()
    last = _ACTIVITY_SYNC_THROTTLE.get(key, 0.0)
    if (now - last) < _ACTIVITY_SYNC_INTERVAL_SECONDS:
        return
    _ACTIVITY_SYNC_THROTTLE[key] = now

    async def _runner():
        try:
            await sync_member_server_tag_role(bot, member, force_rest=False, source=source)
        except Exception:
            pass

    try:
        asyncio.create_task(_runner())
    except RuntimeError:
        pass


async def sync_guild_server_tag_roles(
    bot,
    guild: discord.Guild,
    *,
    scan_recent_channels: bool = False,
    source: str = "sweep",
) -> dict:
    """
    Syncs the configured Server Tag role ('Anak Medusa') across `guild`.
    1. Tries fast REST `GET /guilds/{id}/members?limit=1000` (scans 100% of server members
       in 1 request per 1,000 members; works whenever Server Members Intent is enabled on the app).
    2. If REST member listing returns 403 Forbidden (Server Members Intent is OFF in Developer Portal),
       automatically falls back to scanning role holders, cached members, recent candidates, and
       (when `scan_recent_channels=True`, e.g. `/tag_sync`) recent active authors from text channels.
    Returns a detailed stats dict for diagnostics and slash command output.
    """
    cfg = get_server_tag_config(guild.id)
    stats = {
        "ok": True,
        "enabled": bool(cfg.get("enabled", True)),
        "role_name": str(cfg.get("role_name") or "Anak Medusa"),
        "mode": "none",
        "checked": 0,
        "tagged_found": 0,
        "added": 0,
        "removed": 0,
        "already_ok": 0,
        "forbidden": 0,
        "members_intent_missing": False,
        "error": None,
    }

    if not stats["enabled"]:
        stats["ok"] = False
        stats["error"] = "Auto-Role Server Tag sedang nonaktif di konfigurasi server."
        return stats

    role = resolve_server_tag_role(guild)
    if role is None:
        stats["ok"] = False
        stats["error"] = f"Role `{stats['role_name']}` tidak ditemukan di server."
        return stats
    stats["role_name"] = role.name

    http = getattr(bot, "http", None)
    if http is None:
        stats["ok"] = False
        stats["error"] = "HTTP client bot belum siap."
        return stats

    now = time.monotonic()
    bucket = _RECENT_TAG_CANDIDATES.setdefault(guild.id, set())

    async def _process_raw_member(raw_m: dict) -> bool:
        """Returns False if we hit a role hierarchy 403 Forbidden so caller can short-circuit."""
        user_dict = raw_m.get("user") if isinstance(raw_m, dict) else None
        if not isinstance(user_dict, dict) or user_dict.get("bot"):
            return True
        raw_uid = user_dict.get("id")
        if not raw_uid or not str(raw_uid).isdigit():
            return True
        uid = int(raw_uid)
        if _is_guild_owner(guild, uid):
            return True
        username = str(user_dict.get("username") or uid)
        pg_gid, pg_enabled, pg_tag = _parse_primary_guild_raw(user_dict)
        has_tag = bool(pg_enabled and pg_gid is not None and int(pg_gid) == int(guild.id))
        _TAG_CACHE[(guild.id, uid)] = (has_tag, pg_tag, now)

        role_ids = {str(rid) for rid in (raw_m.get("roles") or [])}
        has_role = str(role.id) in role_ids

        stats["checked"] += 1
        if has_tag:
            stats["tagged_found"] += 1
            if len(bucket) < _MAX_CANDIDATES_PER_GUILD:
                bucket.add(uid)

        if has_tag and not has_role:
            try:
                await http.add_role(
                    guild.id,
                    uid,
                    role.id,
                    reason=f"Memasang Server Tag {pg_tag or guild.name} ({source})",
                )
                stats["added"] += 1
                print(f"🏷️ [ServerTag] +role '{role.name}' -> {username} ({uid}) guild={guild.id} source={source}")
                await _send_server_tag_log(
                    guild,
                    uid,
                    role,
                    action="added",
                    tag_text=pg_tag,
                    source=source,
                    member_label=username,
                )
            except discord.Forbidden:
                stats["forbidden"] += 1
                print(
                    f"⚠️ [ServerTag] Forbidden adding role '{role.name}' in guild={guild.id} "
                    "(pastikan posisi role Bot di ATAS role Anak Medusa & punya izin Manage Roles)"
                )
                return False
            except Exception as e:
                print(f"⚠️ [ServerTag] Error add_role uid={uid}: {e}")
        elif not has_tag and has_role:
            try:
                await http.remove_role(
                    guild.id,
                    uid,
                    role.id,
                    reason=f"Melepas Server Tag {guild.name} ({source})",
                )
                stats["removed"] += 1
                bucket.discard(uid)
                print(f"🏷️ [ServerTag] -role '{role.name}' <- {username} ({uid}) guild={guild.id} source={source}")
                await _send_server_tag_log(
                    guild,
                    uid,
                    role,
                    action="removed",
                    tag_text=pg_tag,
                    source=source,
                    member_label=username,
                )
            except discord.Forbidden:
                stats["forbidden"] += 1
                return False
            except Exception as e:
                print(f"⚠️ [ServerTag] Error remove_role uid={uid}: {e}")
        elif has_tag and has_role:
            stats["already_ok"] += 1
        return True

    # 1. Fast Full Server REST Scan (requires Server Members Intent enabled in Discord Developer Portal)
    try:
        after: Optional[int] = None
        pages = 0
        stats["mode"] = "full_rest_scan"
        while pages < 50:  # up to 50,000 members safety cap
            batch = await http.get_members(guild.id, limit=1000, after=after)
            if not batch:
                break
            pages += 1
            for raw_m in batch:
                ok_continue = await _process_raw_member(raw_m)
                if not ok_continue:
                    return stats
            if len(batch) < 1000:
                break
            last_uid = (batch[-1].get("user") or {}).get("id")
            if not last_uid or not str(last_uid).isdigit():
                break
            after = int(last_uid)
            await asyncio.sleep(0.2)
        return stats
    except discord.Forbidden:
        stats["members_intent_missing"] = True
        stats["mode"] = "active_channels_fallback" if scan_recent_channels else "known_holders_fallback"
    except Exception as e:
        print(f"⚠️ [ServerTag] get_members fallback guild={guild.id}: {e}")
        stats["mode"] = "active_channels_fallback" if scan_recent_channels else "known_holders_fallback"

    # 2. Fallback when Server Members Intent is OFF: collect known holders + recent active chatters
    candidate_ids: set[int] = set(bucket)
    for m in role.members:
        if not m.bot:
            candidate_ids.add(m.id)
    for m in guild.members:
        if not m.bot:
            candidate_ids.add(m.id)

    if scan_recent_channels:
        readable_channels = [
            ch
            for ch in guild.text_channels
            if ch.permissions_for(guild.me).read_message_history and ch.permissions_for(guild.me).view_channel
        ]
        readable_channels.sort(key=lambda c: int(c.last_message_id or 0), reverse=True)
        for ch in readable_channels[:20]:
            try:
                async for msg in ch.history(limit=80):
                    if msg.author and not msg.author.bot:
                        candidate_ids.add(msg.author.id)
                    if len(candidate_ids) >= 350:
                        break
            except Exception:
                continue
            if len(candidate_ids) >= 350:
                break

    for uid in list(candidate_ids):
        try:
            raw_m = await http.get_member(guild.id, uid)
        except (discord.NotFound, discord.Forbidden):
            bucket.discard(uid)
            continue
        except Exception:
            continue
        ok_continue = await _process_raw_member(raw_m)
        if not ok_continue:
            break
        await asyncio.sleep(0.15)

    return stats


async def run_server_tag_role_sweep(bot) -> None:
    """
    Periodic background sweep (every 10 minutes):
    - Uses full REST member scan when Server Members Intent is enabled,
      or checks known role holders / recent candidates otherwise.
    """
    for guild in list(bot.guilds):
        try:
            await sync_guild_server_tag_roles(bot, guild, scan_recent_channels=False, source="sweep")
        except Exception as e:
            print(f"⚠️ [ServerTag] Sweep error guild={guild.id}: {e}")
