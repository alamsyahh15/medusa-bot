from datetime import datetime, timedelta, timezone
from typing import Optional

from ..config import AI_API_KEY, get_ai_global_config, get_ticket_ai_config

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

# (uncached_input_per_1M, cached_input_per_1M, output_per_1M) in USD
MODEL_PRICING_PER_1M: dict[str, tuple[float, float, float]] = {
    "gemini-3.5-flash-lite": (0.30, 0.03, 2.50),
    "gemini-3.1-flash-lite": (0.25, 0.025, 1.50),
    "gemini-3.5-flash": (1.50, 0.15, 9.00),
    "gemini-3.8-flash": (0.75, 0.075, 3.75),
    "gemini-2.5-flash-lite": (0.10, 0.01, 0.40),
    "gemini-2.0-flash-lite": (0.075, 0.01875, 0.30),
    "gemini-2.5-flash": (0.30, 0.03, 2.50),
    "gemini-2.0-flash": (0.10, 0.025, 0.40),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4.1-nano": (0.10, 0.025, 0.40),
}


def get_local_now(tz_name: str = "Asia/Jakarta") -> datetime:
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo(tz_name))
        except Exception:
            pass
    return datetime.now(timezone(timedelta(hours=7)))


def _parse_hhmm(value: str, fallback_h: int, fallback_m: int) -> int:
    try:
        parts = str(value).strip().split(":")
        h = max(0, min(23, int(parts[0])))
        m = max(0, min(59, int(parts[1])))
        return h * 60 + m
    except Exception:
        return fallback_h * 60 + fallback_m


def is_within_work_hours(ticket_cfg: dict, now_dt: Optional[datetime] = None) -> bool:
    tz_name = str(ticket_cfg.get("timezone") or "Asia/Jakarta")
    dt = now_dt or get_local_now(tz_name)
    now_minutes = dt.hour * 60 + dt.minute

    start_min = _parse_hhmm(ticket_cfg.get("work_hours_start", "05:00"), 5, 0)
    end_min = _parse_hhmm(ticket_cfg.get("work_hours_end", "22:00"), 22, 0)

    if start_min == end_min:
        return True
    if start_min < end_min:
        return start_min <= now_minutes < end_min
    return now_minutes >= start_min or now_minutes < end_min


def estimate_cost_usd(
    model_name: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
) -> float:
    model_key = (model_name or "").strip().lower()
    in_price, cached_price, out_price = (0.30, 0.03, 2.50)
    for prefix, rates in sorted(MODEL_PRICING_PER_1M.items(), key=lambda kv: len(kv[0]), reverse=True):
        if model_key.startswith(prefix):
            in_price, cached_price, out_price = rates
            break
    safe_prompt = max(0, int(prompt_tokens))
    safe_cached = min(safe_prompt, max(0, int(cached_tokens)))
    uncached_input = safe_prompt - safe_cached
    safe_completion = max(0, int(completion_tokens))
    cost = (
        (uncached_input / 1_000_000.0) * in_price
        + (safe_cached / 1_000_000.0) * cached_price
        + (safe_completion / 1_000_000.0) * out_price
    )
    return round(cost, 6)


def should_ai_respond_now(
    guild_id: int,
    ticket: dict,
    daily_usage: dict,
    now_dt: Optional[datetime] = None,
) -> tuple[bool, str]:
    ticket_cfg = get_ticket_ai_config(guild_id)
    ai_cfg = get_ai_global_config()

    if not ticket_cfg.get("enabled"):
        return False, "TICKET_AI_DISABLED"
    if not AI_API_KEY:
        return False, "AI_API_KEY_MISSING"
    if int(ticket.get("ai_paused") or 0) == 1:
        return False, "AI_PAUSED_HUMAN_TAKEOVER"
    if str(ticket.get("status") or "") in ("CLOSED", "COMPLETED", "PROOF_UPLOADED", "ESCALATED_ADMIN"):
        return False, f"TICKET_STATUS_{ticket.get('status')}"

    max_turns = int(ai_cfg.get("max_turns_per_ticket") or 15)
    if int(ticket.get("ai_turn_count") or 0) >= max_turns:
        return False, "TURN_LIMIT_EXCEEDED"

    daily_budget = int(ai_cfg.get("daily_token_budget") or 500000)
    used_tokens = int(daily_usage.get("prompt_tokens") or 0) + int(daily_usage.get("completion_tokens") or 0)
    if used_tokens >= daily_budget:
        return False, "BUDGET_EXCEEDED"

    mode = str(ticket_cfg.get("mode") or "ON_DUTY_FALLBACK").upper()
    if mode == "OFF":
        return False, "MODE_OFF"
    if mode == "ALWAYS_ON":
        return True, "ALWAYS_ON"

    in_hours = is_within_work_hours(ticket_cfg, now_dt=now_dt)
    if mode == "AUTO_AFTER_HOURS":
        return (False, "INSIDE_WORK_HOURS") if in_hours else (True, "AFTER_HOURS")

    # ON_DUTY_FALLBACK
    if not in_hours:
        return True, "AFTER_HOURS"
    if int(ticket.get("fallback_triggered") or 0) == 1:
        return True, "ON_DUTY_FALLBACK_ACTIVE"
    if ticket.get("last_ai_msg_at") and not ticket.get("last_admin_msg_at"):
        return True, "AI_SESSION_CONTINUING"

    return False, "WAITING_ADMIN_SLA"


def build_static_fallback_message(reason: str, ticket_cfg: dict) -> str:
    work_start = ticket_cfg.get("work_hours_start", "05:00")
    work_end = ticket_cfg.get("work_hours_end", "22:00")
    if reason == "BUDGET_EXCEEDED":
        return (
            f"Halo kak! Asisten AI lagi nyentuh limit harian nih. "
            f"Kamu tetap bisa pakai tombol **Konfirmasi & Buat Order** / **Ubah Order** di atas, "
            f"atau tunggu admin (jam online `{work_start}–{work_end} WIB`) ya!"
        )
    return (
        f"Halo kak! Asisten AI lagi gangguan sebentar nih. "
        f"Kamu tetap bisa klik tombol di atas atau **Panggil Admin** (jam online `{work_start}–{work_end} WIB`) ya!"
    )
