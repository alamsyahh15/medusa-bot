import copy
import json
import os
import tempfile
from datetime import datetime, timezone
from typing import Callable, Optional

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
CONFIG_FILE = "config.json"
ADMIN_FEE_RATE = 0.007
LEADERBOARD_API = "https://medusablox.com/api/roblox/external/leaderboard"
COMMISSION_API = os.getenv(
    "COMMISSION_API",
    "https://medusablox.com/api/v1/external/commission",
)
ROBLOX_GROUP_IDS = os.getenv("ROBLOX_GROUP_IDS", "")
ROBLOX_API_KEY = os.getenv("ROBLOX_API_KEY", "")
ROBLOX_USER_LOOKUP_API = "https://users.roblox.com/v1/usernames/users"
ROBLOX_EXTERNAL_ORDER_API = os.getenv(
    "ROBLOX_EXTERNAL_ORDER_API",
    "http://localhost:8000/api/roblox/external/order",
)
ROBLOX_EXTERNAL_UPLOAD_PAYMENT_API = os.getenv(
    "ROBLOX_EXTERNAL_UPLOAD_PAYMENT_API",
    "http://localhost:8000/api/roblox/external/order/upload-payment",
)
MARKETPLACE_BASE_DOMAIN = os.getenv(
    "MARKETPLACE_BASE_DOMAIN",
    os.getenv("EXTERNAL_API_DOMAIN", "http://localhost:8000"),
)
MARKETPLACE_ORDER_API = os.getenv(
    "MARKETPLACE_ORDER_API",
    f"{MARKETPLACE_BASE_DOMAIN.rstrip('/')}/api/v1/roblox/external/marketplace/order",
)
MARKETPLACE_UPLOAD_PAYMENT_API = os.getenv(
    "MARKETPLACE_UPLOAD_PAYMENT_API",
    f"{MARKETPLACE_BASE_DOMAIN.rstrip('/')}/api/v1/roblox/external/marketplace/order/upload-payment",
)

# Remote Control Plane Sync (MedusaBlox Dashboard)
MEDUSABLOX_CONFIG_API_URL = os.getenv("MEDUSABLOX_CONFIG_API_URL", "").strip().rstrip("/")
DISCORD_BOT_API_KEY = os.getenv("DISCORD_BOT_API_KEY", "").strip()
BOT_CONFIG_SYNC_INTERVAL_SECONDS = max(15, int(os.getenv("BOT_CONFIG_SYNC_INTERVAL_SECONDS", "45")))

# AI CS Agent Secrets (kept strictly in local VPS .env, never synced to DB)
AI_API_KEY = (
    os.getenv("AI_API_KEY", "").strip()
    or os.getenv("GEMINI_API_KEY", "").strip()
    or os.getenv("OPENAI_API_KEY", "").strip()
)
AI_BASE_URL = os.getenv("AI_BASE_URL", "").strip().rstrip("/")
AI_HTTP_TIMEOUT_SECONDS = max(10, int(os.getenv("AI_HTTP_TIMEOUT_SECONDS", "30")))

DEFAULT_AI_GLOBAL_CONFIG = {
    "provider": os.getenv("AI_PROVIDER", "gemini").strip().lower() or "gemini",
    "model_name": os.getenv("AI_MODEL_NAME", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
    "debounce_seconds": 8,
    "max_wait_seconds": 18,
    "max_turns_per_ticket": 15,
    "daily_token_budget": 500000,
    "system_tone": 'Ramah, santai gaya Gen-Z yang tetap sopan & jelas (pakai "kak"), singkat dan to-the-point.',
    "faq_knowledge_base": (
        "MedusaBlox melayani top up Robux via Instant Group (Via Commun / Group Payout), Gamepass, GIG, dan Send (Via Username), serta Limited Item Roblox.\n"
        "- Jam operasional admin: 09:00–00:00 WIB. Di luar jam operasional, order tetap bisa diproses draft & QRIS, lalu pengiriman Robux dieksekusi saat admin online.\n"
        "- Metode Instant Group mengharuskan akun Roblox sudah join group sesuai minimal hari (bisa dicek otomatis via tool eligibility). Jika belum eligible, hanya bisa via Send (Via Username).\n"
        "- Metode Gamepass dikenakan pajak Roblox 30% (customer buat gamepass sesuai nominal yang diarahkan sistem/admin).\n"
        "- Pembayaran via QRIS dikenakan biaya admin sesuai konfigurasi sistem (0,7%).\n"
        "- Special case Uang Pas: jika customer punya uang pas dan ingin bayar pas sesuai nominal (contoh Rp 45.000), gunakan mode exact_budget agar sistem menghitung ulang Robux = ceil((nominal - biaya admin 0,7%) / rate_robux) dan menerbitkan QRIS pas sesuai nominal tersebut (harga bersih sudah dipotong biaya admin 0,7%).\n"
        "- Pertanyaan Limited Item: wajib cek via tool check_limited_items (dilarang mengarang stok/harga). Untuk beli/nego Limited, eskalasi ke admin.\n"
        "- AI TIDAK boleh menjanjikan diskon tambahan atau mengonfirmasi status pembayaran lunas tanpa pengecekan admin.\n"
        "- Jika masuk delay fallback, sistem akan mention customer pembuat ticket agar mendapat notifikasi."
    ),
}

DEFAULT_TICKET_AI_CONFIG = {
    "enabled": False,
    "mode": "ON_DUTY_FALLBACK",
    "timezone": "Asia/Jakarta",
    "work_hours_start": "09:00",
    "work_hours_end": "00:00",
    "fallback_delay_seconds": 240,
    "ticket_category_id": None,
    "ticket_panel_channel_id": None,
    "ticket_log_channel_id": None,
    "support_role_ids": [],
    "max_open_tickets_per_user": 2,
    "panel_title": "🎫 Ticket Order & Support — MedusaBlox",
    "panel_description": (
        "Mau top up Robux sat-set atau tanya seputar Limited Item? Pilih tombol di bawah ya kak! ⚡\n"
        "• **Order Robux:** input pakai **Robux** atau **Rupiah (IDR)** — langsung cek eligibility Via Commun & hitung harga otomatis\n"
        "• **Support / Tanya Limited:** tanya stok Limited Item in-stock, kendala order, atau info lainnya (dibantu AI CS & Support Role)\n"
        "• Di luar jam admin tetap bisa order & bayar, Robux langsung diproses begitu admin online!"
    ),
    "welcome_message": (
        "Yo kak! 👋 Welcome di ticket self-order MedusaBlox. Cek detail pesanan kamu di bawah ya—"
        "kalau udah pas tinggal klik **Konfirmasi & Buat Order**, scan QRIS, terus upload bukti TF. Sat-set anti ribet! ⚡"
    ),
}

MERCHANT_CONFIG_FILE = "merchant_config.json"
MEDUSABLOX_GUILD_ID = 1479845174430404738
MEDUSABLOX_DISCORD_INVITE_URL = "https://discord.gg/BJ6hQE8zAb"
SLASH_SYNC_COOLDOWN_SECONDS = int(os.getenv("SLASH_SYNC_COOLDOWN_SECONDS", "900"))
FORCE_SLASH_SYNC = os.getenv("FORCE_SLASH_SYNC", "0") == "1"
HTTP_TIMEOUT_SECONDS = int(os.getenv("HTTP_TIMEOUT_SECONDS", "15"))
ENABLE_MEMBERS_INTENT = os.getenv("ENABLE_MEMBERS_INTENT", "0") == "1"
ENABLE_MESSAGE_CONTENT_INTENT = os.getenv("ENABLE_MESSAGE_CONTENT_INTENT", "1") == "1"
CALC_RATES = {
    "group": 147000,
    "gamepass": 135000,
    "gig": 115000,
    "send": 152000,
}
DEFAULT_BULK_DISCOUNT_CONFIG = {
    "enabled": True,
    "min_robux": 10000,
    "discount_percent": 2.0,
}
DEFAULT_SERVER_TAG_DISCOUNT_CONFIG = {
    "enabled": True,
    "min_robux": 1000,
    "discount_percent": 1.0,
    "stack_with_bulk": False,
}
DEFAULT_SERVER_TAG_CONFIG = {
    "enabled": True,
    "role_id": None,
    "role_name": "Anak Medusa",
    "log_channel_id": None,
}
BANK_TRANSFER_MIN_AMOUNT_IDR = 1_000_000
BANK_TRANSFER_ACCOUNT_HOLDER = "Muhamad Alamsyah"
BANK_TRANSFER_ACCOUNTS = [
    {"bank": "BCA", "account_number": "8990567582"},
    {"bank": "BRI", "account_number": "413401047822533"},
    {"bank": "SeaBank", "account_number": "901668523540"},
]
CALC_MIN_ROBUX = 125
CALC_TYPE_ORDER = ["group", "gamepass", "gig", "send"]
CALC_TYPE_LABELS = {
    "group": "Instant Group",
    "gamepass": "Gamepass",
    "gig": "Gig",
    "send": "Send",
}
CALC_TYPE_ICONS = {
    "group": "💎",
    "gamepass": "🎫",
    "gig": "🎁",
    "send": "✈️",
}

# In-memory caches to avoid blocking disk I/O during asyncio Discord events
_CONFIG_CACHE: Optional[dict] = None
_MERCHANT_CONFIG_CACHE: Optional[dict] = None
_REMOTE_GLOBAL_STATE: dict = {
    "admin_fee_rate": ADMIN_FEE_RATE,
    "calc_min_robux": CALC_MIN_ROBUX,
    "calc_rates": dict(CALC_RATES),
    "bulk_discount_config": dict(DEFAULT_BULK_DISCOUNT_CONFIG),
    "server_tag_discount_config": dict(DEFAULT_SERVER_TAG_DISCOUNT_CONFIG),
    "primary_guild_id": MEDUSABLOX_GUILD_ID,
    "discord_invite_url": MEDUSABLOX_DISCORD_INVITE_URL,
    "community_groups": [],
    "reseller_groups": [],
    "ai_global_config": dict(DEFAULT_AI_GLOBAL_CONFIG),
}
_SYNC_CALLBACK: Optional[Callable[[str, dict, Optional[int]], None]] = None
_SUPPRESS_SYNC_PUSH: bool = False


def register_sync_callback(callback: Optional[Callable[[str, dict, Optional[int]], None]]):
    global _SYNC_CALLBACK
    _SYNC_CALLBACK = callback


def emit_bot_sync(scope: str, data: dict, guild_id: Optional[int] = None):
    if _SUPPRESS_SYNC_PUSH or _SYNC_CALLBACK is None:
        return
    try:
        _SYNC_CALLBACK(scope, data, guild_id)
    except Exception:
        pass


def _atomic_write_json(filepath: str, payload: dict):
    directory = os.path.dirname(os.path.abspath(filepath)) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_cfg_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_path, filepath)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def get_admin_fee_rate() -> float:
    return float(_REMOTE_GLOBAL_STATE.get("admin_fee_rate", ADMIN_FEE_RATE))


def get_calc_rates() -> dict:
    return dict(_REMOTE_GLOBAL_STATE.get("calc_rates", CALC_RATES))


def get_calc_min_robux() -> int:
    return int(_REMOTE_GLOBAL_STATE.get("calc_min_robux", CALC_MIN_ROBUX))


def get_bulk_discount_config() -> dict:
    raw = _REMOTE_GLOBAL_STATE.get("bulk_discount_config")
    merged = dict(DEFAULT_BULK_DISCOUNT_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    try:
        min_robux = max(1, min(10_000_000, int(merged.get("min_robux", 10000))))
    except (TypeError, ValueError):
        min_robux = 10000
    try:
        discount_percent = round(max(0.0, min(50.0, float(merged.get("discount_percent", 2.0)))), 2)
    except (TypeError, ValueError):
        discount_percent = 2.0
    return {
        "enabled": bool(merged.get("enabled", True)),
        "min_robux": min_robux,
        "discount_percent": discount_percent,
    }


def get_server_tag_discount_config() -> dict:
    raw = _REMOTE_GLOBAL_STATE.get("server_tag_discount_config")
    merged = dict(DEFAULT_SERVER_TAG_DISCOUNT_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    try:
        min_robux = max(1, min(10_000_000, int(merged.get("min_robux", 1000))))
    except (TypeError, ValueError):
        min_robux = 1000
    try:
        discount_percent = round(max(0.0, min(50.0, float(merged.get("discount_percent", 1.0)))), 2)
    except (TypeError, ValueError):
        discount_percent = 1.0
    return {
        "enabled": bool(merged.get("enabled", True)),
        "min_robux": min_robux,
        "discount_percent": discount_percent,
        "stack_with_bulk": bool(merged.get("stack_with_bulk", False)),
    }


def get_server_tag_config(guild_id: int) -> dict:
    cfg = load_config().get(str(guild_id), {})
    raw = cfg.get("server_tag_config") if isinstance(cfg, dict) else None
    merged = dict(DEFAULT_SERVER_TAG_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    for id_key in ("role_id", "log_channel_id"):
        val = merged.get(id_key)
        if val is not None and str(val).strip().isdigit():
            merged[id_key] = int(str(val).strip())
        else:
            merged[id_key] = None
    role_name = str(merged.get("role_name") or "Anak Medusa").strip()
    merged["role_name"] = role_name or "Anak Medusa"
    merged["enabled"] = bool(merged.get("enabled", True))
    return merged


def get_primary_guild_id() -> int:
    try:
        return int(_REMOTE_GLOBAL_STATE.get("primary_guild_id", MEDUSABLOX_GUILD_ID))
    except (TypeError, ValueError):
        return MEDUSABLOX_GUILD_ID


def get_discord_invite_url() -> str:
    return str(_REMOTE_GLOBAL_STATE.get("discord_invite_url") or MEDUSABLOX_DISCORD_INVITE_URL)


def get_remote_roblox_groups(config_type: str = "community") -> list:
    key = "reseller_groups" if config_type == "reseller" else "community_groups"
    groups = _REMOTE_GLOBAL_STATE.get(key) or []
    return copy.deepcopy(groups) if isinstance(groups, list) else []


def get_ai_global_config() -> dict:
    raw = _REMOTE_GLOBAL_STATE.get("ai_global_config")
    merged = dict(DEFAULT_AI_GLOBAL_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def _normalize_int_id_list(raw_list) -> list[int]:
    if not isinstance(raw_list, list):
        return []
    seen = set()
    result = []
    for item in raw_list:
        s = str(item or "").strip()
        if s.isdigit():
            val = int(s)
            if val not in seen:
                seen.add(val)
                result.append(val)
    return result


def get_ticket_ai_config(guild_id: int) -> dict:
    cfg = load_config().get(str(guild_id), {})
    raw = cfg.get("ticket_ai_config") if isinstance(cfg, dict) else None
    merged = dict(DEFAULT_TICKET_AI_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    for id_key in ("ticket_category_id", "ticket_panel_channel_id", "ticket_log_channel_id"):
        val = merged.get(id_key)
        if val is not None and str(val).strip().isdigit():
            merged[id_key] = int(str(val).strip())
        else:
            merged[id_key] = None
    merged["support_role_ids"] = _normalize_int_id_list(merged.get("support_role_ids"))
    return merged


def get_ticket_support_role_ids(guild_id: int) -> list[int]:
    cfg = get_ticket_ai_config(guild_id)
    support_ids = cfg.get("support_role_ids") or []
    if support_ids:
        return list(support_ids)
    return get_order_role_ids(guild_id)


def set_ticket_ai_config(guild_id: int, updates: dict) -> dict:
    config = load_config()
    guild_key = str(guild_id)
    if guild_key not in config or not isinstance(config[guild_key], dict):
        config[guild_key] = {}

    current = get_ticket_ai_config(guild_id)
    for k, v in (updates or {}).items():
        if k in DEFAULT_TICKET_AI_CONFIG:
            current[k] = v

    for id_key in ("ticket_category_id", "ticket_panel_channel_id", "ticket_log_channel_id"):
        val = current.get(id_key)
        if val is not None and str(val).strip().isdigit():
            current[id_key] = int(str(val).strip())
        else:
            current[id_key] = None
    current["support_role_ids"] = _normalize_int_id_list(current.get("support_role_ids"))

    config[guild_key]["ticket_ai_config"] = current
    save_config(config)

    sync_copy = dict(current)
    for id_key in ("ticket_category_id", "ticket_panel_channel_id", "ticket_log_channel_id"):
        sync_copy[id_key] = str(current[id_key]) if current.get(id_key) else None
    sync_copy["support_role_ids"] = [str(rid) for rid in current.get("support_role_ids", [])]

    emit_bot_sync("guild", {"ticket_ai_config": sync_copy}, guild_id=guild_id)
    return current


def load_config() -> dict:
    global _CONFIG_CACHE
    if _CONFIG_CACHE is not None:
        return _CONFIG_CACHE
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                _CONFIG_CACHE = data if isinstance(data, dict) else {}
                return _CONFIG_CACHE
        except Exception:
            _CONFIG_CACHE = {}
            return _CONFIG_CACHE
    _CONFIG_CACHE = {}
    return _CONFIG_CACHE


def save_config(config: dict):
    global _CONFIG_CACHE
    _CONFIG_CACHE = config
    _atomic_write_json(CONFIG_FILE, config)


def _guild_has_meaningful_config(cfg: Optional[dict]) -> bool:
    if not isinstance(cfg, dict):
        return False
    if (
        cfg.get("static_qris")
        or cfg.get("merchant_name")
        or cfg.get("foreigner_static_qris")
        or cfg.get("lb_channel_id")
        or cfg.get("rating_log_channel_id")
        or cfg.get("order_role_ids")
        or cfg.get("order_role_id")
        or cfg.get("autodelete_url_enabled")
        or cfg.get("autodelete_whitelist_role_ids")
        or (isinstance(cfg.get("ticket_ai_config"), dict) and cfg["ticket_ai_config"].get("enabled"))
    ):
        return True
    for k, v in cfg.items():
        if str(k).startswith("sticky_") and isinstance(v, dict) and v.get("channel_id"):
            return True
    return False


def apply_remote_config_payload(payload: dict) -> Optional[dict]:
    """
    Merges remote config payload from MedusaBlox Laravel API into in-memory caches
    and writes atomic local JSON fallbacks without triggering push-back loops.
    Returns remote stock_info dict if present.
    """
    global _SUPPRESS_SYNC_PUSH, ADMIN_FEE_RATE, CALC_MIN_ROBUX, MEDUSABLOX_GUILD_ID, MEDUSABLOX_DISCORD_INVITE_URL

    if not isinstance(payload, dict):
        return None

    _SUPPRESS_SYNC_PUSH = True
    try:
        # 1. Global settings
        g = payload.get("global")
        if isinstance(g, dict):
            if "admin_fee_rate" in g:
                ADMIN_FEE_RATE = float(g["admin_fee_rate"])
                _REMOTE_GLOBAL_STATE["admin_fee_rate"] = ADMIN_FEE_RATE
            if "calc_min_robux" in g:
                CALC_MIN_ROBUX = max(1, int(g["calc_min_robux"]))
                _REMOTE_GLOBAL_STATE["calc_min_robux"] = CALC_MIN_ROBUX
            if isinstance(g.get("calc_rates"), dict):
                merged_rates = dict(CALC_RATES)
                for k in CALC_TYPE_ORDER:
                    if k in g["calc_rates"]:
                        merged_rates[k] = max(0, int(g["calc_rates"][k]))
                CALC_RATES.clear()
                CALC_RATES.update(merged_rates)
                _REMOTE_GLOBAL_STATE["calc_rates"] = dict(merged_rates)
            if isinstance(g.get("bulk_discount_config"), dict):
                merged_disc = dict(DEFAULT_BULK_DISCOUNT_CONFIG)
                merged_disc.update(g["bulk_discount_config"])
                _REMOTE_GLOBAL_STATE["bulk_discount_config"] = merged_disc
            if isinstance(g.get("server_tag_discount_config"), dict):
                merged_tag_disc = dict(DEFAULT_SERVER_TAG_DISCOUNT_CONFIG)
                merged_tag_disc.update(g["server_tag_discount_config"])
                _REMOTE_GLOBAL_STATE["server_tag_discount_config"] = merged_tag_disc
            if g.get("primary_guild_id"):
                try:
                    MEDUSABLOX_GUILD_ID = int(g["primary_guild_id"])
                    _REMOTE_GLOBAL_STATE["primary_guild_id"] = MEDUSABLOX_GUILD_ID
                except (TypeError, ValueError):
                    pass
            if g.get("discord_invite_url"):
                MEDUSABLOX_DISCORD_INVITE_URL = str(g["discord_invite_url"])
                _REMOTE_GLOBAL_STATE["discord_invite_url"] = MEDUSABLOX_DISCORD_INVITE_URL
            if isinstance(g.get("community_groups"), list):
                _REMOTE_GLOBAL_STATE["community_groups"] = g["community_groups"]
            if isinstance(g.get("reseller_groups"), list):
                _REMOTE_GLOBAL_STATE["reseller_groups"] = g["reseller_groups"]
            if isinstance(g.get("ai_global_config"), dict):
                merged_ai = dict(DEFAULT_AI_GLOBAL_CONFIG)
                merged_ai.update(g["ai_global_config"])
                _REMOTE_GLOBAL_STATE["ai_global_config"] = merged_ai

        # 2. Guild configs (preserve local ephemeral keys and never wipe populated local config with empty remote rows)
        remote_guilds = payload.get("guilds")
        if isinstance(remote_guilds, dict):
            current = load_config()
            if not remote_guilds and any(
                not str(k).startswith("__") and _guild_has_meaningful_config(v)
                for k, v in current.items()
            ):
                # Remote DB has no guilds configured yet; keep existing local config intact
                pass
            else:
                next_config = {}
                for k, v in current.items():
                    if str(k).startswith("__"):
                        next_config[k] = v

                for guild_key, gcfg in remote_guilds.items():
                    if not isinstance(gcfg, dict):
                        continue
                    normalized = dict(gcfg)
                    # Normalize numeric Snowflake IDs expected by existing discord.py handlers
                    for id_field in ("lb_channel_id", "lb_message_id", "rating_log_channel_id", "autodelete_automod_rule_id"):
                        if normalized.get(id_field) is not None:
                            try:
                                normalized[id_field] = int(normalized[id_field])
                            except (TypeError, ValueError):
                                normalized.pop(id_field, None)
                    for list_field in ("order_role_ids", "autodelete_whitelist_role_ids"):
                        if isinstance(normalized.get(list_field), list):
                            parsed_ids = []
                            for rid in normalized[list_field]:
                                try:
                                    parsed_ids.append(int(rid))
                                except (TypeError, ValueError):
                                    continue
                            normalized[list_field] = parsed_ids
                    for sk, sv in list(normalized.items()):
                        if str(sk).startswith("sticky_") and isinstance(sv, dict):
                            st_copy = dict(sv)
                            if st_copy.get("channel_id") is not None:
                                try:
                                    st_copy["channel_id"] = int(st_copy["channel_id"])
                                except (TypeError, ValueError):
                                    st_copy["channel_id"] = None
                            if st_copy.get("message_id") is not None:
                                try:
                                    st_copy["message_id"] = int(st_copy["message_id"])
                                except (TypeError, ValueError):
                                    st_copy["message_id"] = None
                            local_existing_sticky = (
                                current.get(str(guild_key), {}).get(sk)
                                if isinstance(current.get(str(guild_key)), dict)
                                else None
                            )
                            if (
                                st_copy.get("message_id") is None
                                and isinstance(local_existing_sticky, dict)
                                and local_existing_sticky.get("channel_id") == st_copy.get("channel_id")
                                and local_existing_sticky.get("message_id")
                            ):
                                st_copy["message_id"] = local_existing_sticky["message_id"]
                            normalized[sk] = st_copy

                    if isinstance(normalized.get("ticket_ai_config"), dict):
                        tac = dict(DEFAULT_TICKET_AI_CONFIG)
                        tac.update(normalized["ticket_ai_config"])
                        for id_key in ("ticket_category_id", "ticket_panel_channel_id", "ticket_log_channel_id"):
                            val = tac.get(id_key)
                            if val is not None and str(val).strip().isdigit():
                                tac[id_key] = int(str(val).strip())
                            else:
                                tac[id_key] = None
                        tac["support_role_ids"] = _normalize_int_id_list(tac.get("support_role_ids"))
                        normalized["ticket_ai_config"] = tac

                    local_g = current.get(str(guild_key))
                    if (
                        isinstance(local_g, dict)
                        and normalized.get("lb_channel_id")
                        and not normalized.get("lb_message_id")
                        and local_g.get("lb_channel_id") == normalized.get("lb_channel_id")
                        and local_g.get("lb_message_id")
                    ):
                        normalized["lb_message_id"] = local_g["lb_message_id"]

                    # Guard: if remote guild row has no meaningful settings yet (e.g. freshly created by heartbeat)
                    # while local config.json already has settings, preserve local config instead of wiping it.
                    if not _guild_has_meaningful_config(normalized) and _guild_has_meaningful_config(local_g):
                        merged_local = dict(local_g)
                        if normalized.get("rating_order_counter", 0) > merged_local.get("rating_order_counter", 0):
                            merged_local["rating_order_counter"] = normalized["rating_order_counter"]
                        next_config[str(guild_key)] = merged_local
                    else:
                        next_config[str(guild_key)] = normalized

                save_config(next_config)

        # 3. Merchant catalog
        remote_merchants = payload.get("merchants")
        if isinstance(remote_merchants, dict) and remote_merchants:
            save_merchant_config(remote_merchants)

        stock_info = payload.get("stock_info")
        return stock_info if isinstance(stock_info, dict) else None
    finally:
        _SUPPRESS_SYNC_PUSH = False


def get_bot_meta() -> dict:
    return load_config().get("__meta__", {})


def set_bot_meta_value(key: str, value):
    config = load_config()
    meta = config.get("__meta__", {})
    meta[key] = value
    config["__meta__"] = meta
    save_config(config)


def should_sync_slash_commands() -> tuple[bool, int]:
    if FORCE_SLASH_SYNC:
        return True, 0

    last_synced_at = get_bot_meta().get("last_slash_sync_at", 0)
    try:
        last_synced_at = int(last_synced_at)
    except (TypeError, ValueError):
        last_synced_at = 0

    now_ts = int(datetime.now(timezone.utc).timestamp())
    elapsed = now_ts - last_synced_at
    if elapsed >= SLASH_SYNC_COOLDOWN_SECONDS:
        return True, 0

    return False, SLASH_SYNC_COOLDOWN_SECONDS - elapsed


def get_guild_config(guild_id: int) -> Optional[dict]:
    return load_config().get(str(guild_id))


def has_qris_config(guild_id: int) -> bool:
    cfg = get_guild_config(guild_id) or {}
    return bool(cfg.get("static_qris") and cfg.get("merchant_name"))


def set_guild_config(guild_id: int, qris: str, merchant: str, foreigner_qris: Optional[str] = None):
    config = load_config()
    guild_key = str(guild_id)
    if guild_key not in config:
        config[guild_key] = {}
    config[guild_key]["static_qris"] = qris
    config[guild_key]["merchant_name"] = merchant
    if foreigner_qris:
        config[guild_key]["foreigner_static_qris"] = foreigner_qris
    else:
        config[guild_key].pop("foreigner_static_qris", None)
    save_config(config)
    emit_bot_sync(
        "guild",
        {
            "static_qris": qris,
            "merchant_name": merchant,
            "foreigner_static_qris": foreigner_qris or None,
        },
        guild_id=guild_id,
    )


def delete_guild_config(guild_id: int):
    config = load_config()
    guild_key = str(guild_id)
    if guild_key in config:
        config[guild_key].pop("static_qris", None)
        config[guild_key].pop("merchant_name", None)
        config[guild_key].pop("foreigner_static_qris", None)
        if not config[guild_key]:
            del config[guild_key]
        save_config(config)
    emit_bot_sync(
        "guild",
        {
            "static_qris": None,
            "merchant_name": None,
            "foreigner_static_qris": None,
        },
        guild_id=guild_id,
    )


def set_leaderboard_config(guild_id: int, channel_id: int, message_id: int = None):
    config = load_config()
    guild_key = str(guild_id)
    if guild_key not in config:
        config[guild_key] = {}
    prev_channel_id = config[guild_key].get("lb_channel_id")
    config[guild_key]["lb_channel_id"] = channel_id
    if message_id:
        config[guild_key]["lb_message_id"] = message_id
    save_config(config)
    # Only push to Laravel when the configured channel actually changed (avoid 5-min scheduler noise)
    if str(prev_channel_id or "") != str(channel_id):
        emit_bot_sync(
            "guild",
            {
                "lb_channel_id": str(channel_id),
                "lb_message_id": str(message_id) if message_id else None,
            },
            guild_id=guild_id,
        )


def delete_leaderboard_config(guild_id: int):
    config = load_config()
    guild_key = str(guild_id)
    if guild_key in config:
        config[guild_key].pop("lb_channel_id", None)
        config[guild_key].pop("lb_message_id", None)
        if not config[guild_key]:
            del config[guild_key]
        save_config(config)
    emit_bot_sync(
        "guild",
        {"lb_channel_id": None, "lb_message_id": None},
        guild_id=guild_id,
    )


def get_leaderboard_config(guild_id: int) -> Optional[dict]:
    cfg = load_config().get(str(guild_id), {})
    channel_id = cfg.get("lb_channel_id")
    if not channel_id:
        return None
    return {"channel_id": int(channel_id), "message_id": int(cfg["lb_message_id"]) if cfg.get("lb_message_id") else None}


def set_rating_log_config(guild_id: int, channel_id: int):
    config = load_config()
    guild_key = str(guild_id)
    if guild_key not in config:
        config[guild_key] = {}
    config[guild_key]["rating_log_channel_id"] = channel_id
    save_config(config)
    emit_bot_sync("guild", {"rating_log_channel_id": str(channel_id)}, guild_id=guild_id)


def delete_rating_log_config(guild_id: int):
    config = load_config()
    guild_key = str(guild_id)
    if guild_key in config:
        config[guild_key].pop("rating_log_channel_id", None)
        if not config[guild_key]:
            del config[guild_key]
        save_config(config)
    emit_bot_sync("guild", {"rating_log_channel_id": None}, guild_id=guild_id)


def get_rating_log_config(guild_id: int) -> Optional[dict]:
    cfg = load_config().get(str(guild_id), {})
    channel_id = cfg.get("rating_log_channel_id")
    if not channel_id:
        return None
    return {"channel_id": int(channel_id)}


def get_all_rating_log_configs() -> list:
    config = load_config()
    results = []
    for guild_key, cfg in config.items():
        if str(guild_key).startswith("__") or not isinstance(cfg, dict):
            continue
        channel_id = cfg.get("rating_log_channel_id")
        if channel_id:
            try:
                results.append({
                    "guild_id": int(guild_key),
                    "channel_id": int(channel_id),
                })
            except (ValueError, TypeError):
                continue
    return results


def get_next_rating_order_id(guild_id: int, custom_order_id: Optional[str] = None) -> str:
    config = load_config()
    guild_key = str(guild_id)
    if guild_key not in config:
        config[guild_key] = {}

    cleaned_custom = (custom_order_id or "").strip()
    if cleaned_custom:
        if cleaned_custom.isdigit():
            config[guild_key]["rating_order_counter"] = int(cleaned_custom)
            save_config(config)
            emit_bot_sync("guild", {"rating_order_counter": int(cleaned_custom)}, guild_id=guild_id)
        return cleaned_custom

    current_counter = int(config[guild_key].get("rating_order_counter", 0) or 0) + 1
    config[guild_key]["rating_order_counter"] = current_counter
    save_config(config)
    emit_bot_sync("guild", {"rating_order_counter": current_counter}, guild_id=guild_id)
    return f"{current_counter:04d}"


def save_rating_session(message_id: int, data: dict):
    config = load_config()
    sessions = config.get("__rating_sessions__", {})
    if not isinstance(sessions, dict):
        sessions = {}
    sessions[str(message_id)] = data
    if len(sessions) > 200:
        oldest_keys = list(sessions.keys())[:-200]
        for k in oldest_keys:
            sessions.pop(k, None)
    config["__rating_sessions__"] = sessions
    save_config(config)


def get_rating_session(message_id: int) -> Optional[dict]:
    if not message_id:
        return None
    sessions = load_config().get("__rating_sessions__", {})
    if not isinstance(sessions, dict):
        return None
    return sessions.get(str(message_id))


def delete_rating_session(message_id: int):
    if not message_id:
        return
    config = load_config()
    sessions = config.get("__rating_sessions__", {})
    if isinstance(sessions, dict) and str(message_id) in sessions:
        sessions.pop(str(message_id), None)
        config["__rating_sessions__"] = sessions
        save_config(config)


def save_dm_order_session(message_id: int, data: dict):
    config = load_config()
    sessions = config.get("__dm_order_sessions__", {})
    if not isinstance(sessions, dict):
        sessions = {}
    sessions[str(message_id)] = data
    if len(sessions) > 200:
        oldest_keys = list(sessions.keys())[:-200]
        for k in oldest_keys:
            sessions.pop(k, None)
    config["__dm_order_sessions__"] = sessions
    save_config(config)


def get_dm_order_session(message_id: int) -> Optional[dict]:
    if not message_id:
        return None
    sessions = load_config().get("__dm_order_sessions__", {})
    if not isinstance(sessions, dict):
        return None
    return sessions.get(str(message_id))


def delete_dm_order_session(message_id: int):
    if not message_id:
        return
    config = load_config()
    sessions = config.get("__dm_order_sessions__", {})
    if isinstance(sessions, dict) and str(message_id) in sessions:
        sessions.pop(str(message_id), None)
        config["__dm_order_sessions__"] = sessions
        save_config(config)


def set_order_role_config(guild_id: int, role_ids):
    config = load_config()
    guild_key = str(guild_id)
    if guild_key not in config:
        config[guild_key] = {}
    normalized_role_ids = []
    for role_id in role_ids or []:
        role_id = int(role_id)
        if role_id not in normalized_role_ids:
            normalized_role_ids.append(role_id)
    if not normalized_role_ids:
        config[guild_key].pop("order_role_id", None)
        config[guild_key].pop("order_role_ids", None)
        if not config[guild_key]:
            del config[guild_key]
    else:
        config[guild_key]["order_role_ids"] = normalized_role_ids
        config[guild_key].pop("order_role_id", None)
    save_config(config)
    emit_bot_sync("guild", {"order_role_ids": [str(rid) for rid in normalized_role_ids]}, guild_id=guild_id)


def get_order_role_ids(guild_id: int):
    cfg = load_config().get(str(guild_id), {})
    role_ids = cfg.get("order_role_ids")
    if role_ids:
        return [int(role_id) for role_id in role_ids]
    legacy_role_id = cfg.get("order_role_id")
    if legacy_role_id:
        return [int(legacy_role_id)]
    return []


def get_autodelete_config(guild_id: int) -> dict:
    cfg = load_config().get(str(guild_id), {})
    enabled = bool(cfg.get("autodelete_url_enabled", False))
    raw_roles = cfg.get("autodelete_whitelist_role_ids") or []
    whitelist_role_ids = []
    for role_id in raw_roles:
        try:
            rid = int(role_id)
            if rid != int(guild_id) and rid not in whitelist_role_ids:
                whitelist_role_ids.append(rid)
        except (ValueError, TypeError):
            continue
    return {
        "enabled": enabled,
        "whitelist_role_ids": whitelist_role_ids,
        "automod_rule_id": cfg.get("autodelete_automod_rule_id"),
    }


def set_autodelete_config(
    guild_id: int,
    enabled: bool,
    whitelist_role_ids: Optional[list] = None,
    automod_rule_id: Optional[int] = None,
) -> dict:
    config = load_config()
    guild_key = str(guild_id)
    if guild_key not in config:
        config[guild_key] = {}

    normalized_role_ids = []
    if whitelist_role_ids is None:
        existing = config[guild_key].get("autodelete_whitelist_role_ids") or []
        whitelist_role_ids = existing

    for role_id in whitelist_role_ids or []:
        try:
            rid = int(role_id)
            if rid != int(guild_id) and rid not in normalized_role_ids:
                normalized_role_ids.append(rid)
        except (ValueError, TypeError):
            continue

    config[guild_key]["autodelete_url_enabled"] = bool(enabled)
    config[guild_key]["autodelete_whitelist_role_ids"] = normalized_role_ids
    if automod_rule_id is not None:
        config[guild_key]["autodelete_automod_rule_id"] = int(automod_rule_id)
    save_config(config)

    sync_payload = {
        "autodelete_url_enabled": bool(enabled),
        "autodelete_whitelist_role_ids": [str(rid) for rid in normalized_role_ids],
    }
    if automod_rule_id is not None:
        sync_payload["autodelete_automod_rule_id"] = str(int(automod_rule_id))
    emit_bot_sync("guild", sync_payload, guild_id=guild_id)

    return {
        "enabled": bool(enabled),
        "whitelist_role_ids": normalized_role_ids,
        "automod_rule_id": config[guild_key].get("autodelete_automod_rule_id"),
    }


def load_merchant_config() -> dict:
    global _MERCHANT_CONFIG_CACHE
    if _MERCHANT_CONFIG_CACHE is not None:
        return _MERCHANT_CONFIG_CACHE
    if os.path.exists(MERCHANT_CONFIG_FILE):
        with open(MERCHANT_CONFIG_FILE, "r", encoding="utf-8") as f:
            try:
                data = json.load(f)
                _MERCHANT_CONFIG_CACHE = data if isinstance(data, dict) else {}
                return _MERCHANT_CONFIG_CACHE
            except Exception:
                _MERCHANT_CONFIG_CACHE = {}
                return _MERCHANT_CONFIG_CACHE
    _MERCHANT_CONFIG_CACHE = {}
    return _MERCHANT_CONFIG_CACHE


def save_merchant_config(config: dict):
    global _MERCHANT_CONFIG_CACHE
    _MERCHANT_CONFIG_CACHE = config
    _atomic_write_json(MERCHANT_CONFIG_FILE, config)


def set_merchant_config(merchant_code: str, merchant_name: str) -> dict:
    config = load_merchant_config()
    code_upper = merchant_code.strip().upper()
    if code_upper not in config:
        config[code_upper] = {
            "merchant_code": code_upper,
            "merchant_name": merchant_name.strip(),
            "products": [],
        }
    else:
        config[code_upper]["merchant_code"] = code_upper
        config[code_upper]["merchant_name"] = merchant_name.strip()
    save_merchant_config(config)
    return config[code_upper]


def add_merchant_product(merchant_code: str, product_name: str, price: int) -> tuple[bool, str]:
    config = load_merchant_config()
    code_upper = merchant_code.strip().upper()
    if code_upper not in config:
        return False, f"Merchant code `{code_upper}` belum terdaftar di `merchant_config.json`."

    products = config[code_upper].get("products", [])
    product_name_clean = product_name.strip()

    updated = False
    for prod in products:
        if prod.get("product_name", "").lower() == product_name_clean.lower():
            prod["product_name"] = product_name_clean
            prod["price"] = price
            updated = True
            break

    if not updated:
        products.append({"product_name": product_name_clean, "price": price})

    config[code_upper]["products"] = products
    save_merchant_config(config)
    emit_bot_sync(
        "merchant",
        {
            "action": "upsert",
            "merchant_code": code_upper,
            "merchant_name": config[code_upper].get("merchant_name", code_upper),
            "product_name": product_name_clean,
            "price": int(price),
        },
    )
    action_text = "diupdate" if updated else "ditambahkan"
    return True, f"Produk `{product_name_clean}` berhasil {action_text} ke merchant `{code_upper}`."


def get_merchant_codes() -> list[str]:
    return list(load_merchant_config().keys())


def get_merchant(merchant_code: str) -> Optional[dict]:
    return load_merchant_config().get(merchant_code.strip().upper())


def delete_merchant_product(merchant_code: str, product_name: str) -> tuple[bool, str]:
    config = load_merchant_config()
    code_upper = merchant_code.strip().upper()
    if code_upper not in config:
        return False, f"Merchant code `{code_upper}` belum terdaftar di `merchant_config.json`."

    products = config[code_upper].get("products", [])
    product_name_clean = product_name.strip()

    new_products = [p for p in products if p.get("product_name", "").lower() != product_name_clean.lower()]
    if len(new_products) == len(products):
        return False, f"Produk `{product_name_clean}` tidak ditemukan pada merchant `{code_upper}`."

    config[code_upper]["products"] = new_products
    save_merchant_config(config)
    emit_bot_sync(
        "merchant",
        {
            "action": "delete",
            "merchant_code": code_upper,
            "product_name": product_name_clean,
        },
    )
    return True, f"Produk `{product_name_clean}` berhasil dihapus dari merchant `{code_upper}`."


def get_merchant_product_names(merchant_code: str) -> list[str]:
    merchant = get_merchant(merchant_code)
    if not merchant:
        return []
    return [p.get("product_name", "") for p in merchant.get("products", []) if p.get("product_name")]


def get_all_product_names() -> list[str]:
    config = load_merchant_config()
    all_names = []
    for merchant in config.values():
        m_name = merchant.get("merchant_name")
        if m_name and m_name not in all_names:
            all_names.append(m_name)
        for p in merchant.get("products", []):
            name = p.get("product_name")
            if name and name not in all_names:
                all_names.append(name)
    return all_names


def get_sticky_config(guild_id: int, sticky_type: str) -> Optional[dict]:
    cfg = load_config().get(str(guild_id), {})
    key = f"sticky_{sticky_type}"
    sticky_cfg = cfg.get(key)
    if not isinstance(sticky_cfg, dict) or not sticky_cfg.get("channel_id"):
        return None
    return sticky_cfg


def set_sticky_config(
    guild_id: int,
    sticky_type: str,
    channel_id: int,
    message_id: Optional[int] = None,
    extra: Optional[dict] = None,
) -> dict:
    config = load_config()
    guild_key = str(guild_id)
    if guild_key not in config:
        config[guild_key] = {}
    key = f"sticky_{sticky_type}"
    current = config[guild_key].get(key)
    if not isinstance(current, dict):
        current = {}
    prev_channel_id = current.get("channel_id")
    current["channel_id"] = int(channel_id)
    current["message_id"] = int(message_id) if message_id else None
    if extra and isinstance(extra, dict):
        current.update(extra)
    config[guild_key][key] = current
    save_config(config)

    # Only push to Laravel when the sticky channel itself changes (ignore routine message_id refreshes on chat)
    if str(prev_channel_id or "") != str(int(channel_id)) or (extra and isinstance(extra, dict)):
        sync_copy = dict(current)
        sync_copy["channel_id"] = str(current["channel_id"])
        sync_copy["message_id"] = str(current["message_id"]) if current.get("message_id") else None
        emit_bot_sync(
            "guild",
            {"sticky_update": {"type": sticky_type, "config": sync_copy}},
            guild_id=guild_id,
        )
    return current


def delete_sticky_config(guild_id: int, sticky_type: str) -> Optional[dict]:
    config = load_config()
    guild_key = str(guild_id)
    key = f"sticky_{sticky_type}"
    if guild_key in config and key in config[guild_key]:
        removed = config[guild_key].pop(key, None)
        if not config[guild_key]:
            del config[guild_key]
        save_config(config)
        emit_bot_sync(
            "guild",
            {"sticky_update": {"type": sticky_type, "delete": True}},
            guild_id=guild_id,
        )
        return removed
    return None
