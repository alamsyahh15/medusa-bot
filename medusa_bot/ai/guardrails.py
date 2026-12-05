from datetime import datetime, timedelta, timezone
from typing import Optional

from ..config import AI_API_KEY, get_ai_global_config, get_ticket_ai_config

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

# Conservative per-1M-token USD pricing estimates for local budget visibility
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.1-flash-lite": (0.25, 1.50),
    "gemini-3.5-flash": (1.50, 9.00),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.0-flash-lite": (0.075, 0.30),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.0-flash": (0.10, 0.40),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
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

    start_min = _parse_hhmm(ticket_cfg.get("work_hours_start", "09:00"), 9, 0)
    end_min = _parse_hhmm(ticket_cfg.get("work_hours_end", "22:00"), 22, 0)

    if start_min == end_min:
        return True
    if start_min < end_min:
        return start_min <= now_minutes < end_min
    # Overnight window (e.g. 20:00 -> 04:00)
    return now_minutes >= start_min or now_minutes < end_min


def estimate_cost_usd(model_name: str, prompt_tokens: int, completion_tokens: int) -> float:
    model_key = (model_name or "").strip().lower()
    in_price, out_price = (0.15, 0.60)
    for prefix, rates in MODEL_PRICING_PER_1M.items():
        if model_key.startswith(prefix):
            in_price, out_price = rates
            break
    cost = (max(0, prompt_tokens) / 1_000_000.0) * in_price + (
        max(0, completion_tokens) / 1_000_000.0
    ) * out_price
    return round(cost, 6)


def should_ai_respond_now(
    guild_id: int,
    ticket: dict,
    daily_usage: dict,
    now_dt: Optional[datetime] = None,
) -> tuple[bool, str]:
    """
    Evaluates all operational & cost guardrails before invoking the LLM API.
    """
    ticket_cfg = get_ticket_ai_config(guild_id)
    ai_cfg = get_ai_global_config()

    if not ticket_cfg.get("enabled"):
        return False, "TICKET_AI_DISABLED"
    if not AI_API_KEY:
        return False, "AI_API_KEY_MISSING"
    if int(ticket.get("ai_paused") or 0) == 1:
        return False, "AI_PAUSED_HUMAN_TAKEOVER"
    if str(ticket.get("status") or "") in ("CLOSED", "PROOF_UPLOADED", "ESCALATED_ADMIN"):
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

    # ON_DUTY_FALLBACK (default recommended mode)
    if not in_hours:
        return True, "AFTER_HOURS"
    if int(ticket.get("fallback_triggered") or 0) == 1:
        return True, "ON_DUTY_FALLBACK_ACTIVE"
    if ticket.get("last_ai_msg_at") and not ticket.get("last_admin_msg_at"):
        return True, "AI_SESSION_CONTINUING"

    return False, "WAITING_ADMIN_SLA"


def build_static_fallback_message(reason: str, ticket_cfg: dict) -> str:
    work_start = ticket_cfg.get("work_hours_start", "09:00")
    work_end = ticket_cfg.get("work_hours_end", "22:00")
    if reason == "BUDGET_EXCEEDED":
        return (
            f"Halo kak! Asisten otomatis kami sedang mencapai batas harian. "
            f"Admin kami (jam operasional `{work_start}–{work_end} WIB`) akan segera membalas ticket ini ya. "
            "Sambil menunggu, kakak bisa langsung tulis jumlah Robux, metode, dan username Roblox di sini."
        )
    return (
        f"Halo kak! Saat ini asisten otomatis sedang mengalami gangguan sementara. "
        f"Pesan kakak sudah kami catat dan akan segera dibantu admin (jam operasional `{work_start}–{work_end} WIB`). "
        "Klik tombol **Panggil Admin** di atas jika butuh prioritas ya."
    )
