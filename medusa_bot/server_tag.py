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


def _extract_primary_guild_from_obj(user: object) -> Optional[tuple[Optional[int], bool, Optional[str]]]:
    """
    Reads discord.py >= 2.6 native PrimaryGuild attribute if available.
    Returns (identity_guild_id, identity_enabled, tag) or None if unavailable.
    """
    pg = getattr(user, "primary_guild", None)
    if pg is None:
        return None
    pg_id = getattr(pg, "id", None)
    pg_enabled = getattr(pg, "identity_enabled", None)
    pg_tag = getattr(pg, "tag", None)
    if pg_id is None and pg_enabled is None and pg_tag is None:
        return None
    try:
        guild_id_int = int(pg_id) if pg_id is not None else None
    except (TypeError, ValueError):
        guild_id_int = None
    return guild_id_int, bool(pg_enabled), (str(pg_tag) if pg_tag else None)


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
    member: discord.Member,
    role: discord.Role,
    *,
    action: str,
    tag_text: Optional[str],
    source: str,
) -> None:
    cfg = get_server_tag_config(guild.id)
    log_channel_id = cfg.get("log_channel_id")
    if not log_channel_id:
        return
    ch = guild.get_channel(int(log_channel_id))
    if not isinstance(ch, discord.TextChannel):
        return
    is_added = action == "added"
    embed = discord.Embed(
        title="🏷️ Role Server Tag Diberikan" if is_added else "🏷️ Role Server Tag Dicabut",
        description=(
            f"{member.mention} (`{member}`) memasang Server Tag **`{tag_text or 'MDS'}`** dan otomatis mendapat role {role.mention}! 🎉"
            if is_added
            else f"{member.mention} (`{member}`) melepas Server Tag server ini sehingga role {role.mention} otomatis dicabut."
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

    if role is None:
        return has_tag, f"Role `{cfg.get('role_name') or 'Anak Medusa'}` tidak ditemukan di server."

    # Track active holder so periodic sweep can revoke even without Members Intent
    bucket = _RECENT_TAG_CANDIDATES.setdefault(guild.id, set())
    if has_tag or role in member.roles:
        if len(bucket) < _MAX_CANDIDATES_PER_GUILD:
            bucket.add(member.id)

    has_role = role in member.roles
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


async def run_server_tag_role_sweep(bot) -> None:
    """
    Periodic background sweep (every 10 minutes):
    - Checks current holders of the Server Tag role (plus recently seen candidates)
    - Automatically revokes the role if a member removed the Server Tag, or assigns if adopted
    """
    for guild in list(bot.guilds):
        cfg = get_server_tag_config(guild.id)
        if not cfg.get("enabled", True):
            continue
        role = resolve_server_tag_role(guild)
        if role is None:
            continue

        candidate_ids: set[int] = set(_RECENT_TAG_CANDIDATES.get(guild.id, set()))
        for m in role.members:
            if not m.bot:
                candidate_ids.add(m.id)

        # If Server Members Intent populated guild.members, also pick up anyone wearing the tag natively
        for m in guild.members:
            if m.bot:
                continue
            native = _extract_primary_guild_from_obj(m)
            if native is not None:
                pg_gid, pg_enabled, _ = native
                if pg_enabled and pg_gid is not None and int(pg_gid) == int(guild.id) and role not in m.roles:
                    candidate_ids.add(m.id)

        for uid in list(candidate_ids):
            member = guild.get_member(uid)
            if member is None:
                try:
                    member = await guild.fetch_member(uid)
                except (discord.NotFound, discord.Forbidden):
                    _RECENT_TAG_CANDIDATES.get(guild.id, set()).discard(uid)
                    continue
                except Exception:
                    continue
            if member.bot:
                continue
            try:
                await sync_member_server_tag_role(bot, member, force_rest=True, source="sweep")
            except Exception as e:
                print(f"⚠️ [ServerTag] Sweep error uid={uid} guild={guild.id}: {e}")
            await asyncio.sleep(0.25)
