from datetime import datetime, timedelta, timezone
from typing import Any

import discord

from ..config import CALC_TYPE_LABELS, get_calc_min_robux, get_calc_rates
from ..helpers import (
    format_remaining_time,
    format_rupiah,
    get_configured_roblox_groups,
    get_group_membership,
    lookup_roblox_user,
    sanitize_roblox_username,
)
from ..stock import format_robux_amount, load_stock_info
from ..tickets.manager import (
    compute_deterministic_quote,
    confirm_and_create_ticket_order,
    escalate_ticket,
    get_missing_draft_slots,
    normalize_order_method,
    supersede_previous_qris_message,
)
from ..tickets.store import get_ticket_store

TOOL_DEFINITIONS: list[dict] = [
    {
        "name": "update_order_draft",
        "description": (
            "Simpan atau ubah draft order customer secara deterministik (jumlah Robux, metode, atau username Roblox). "
            "Wajib dipanggil setiap kali customer menyebut atau merevisi nominal/metode/username. "
            "Jika QRIS lama masih aktif saat nominal berubah, QRIS lama akan otomatis dibatalkan (SUPERSEDED)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "robux_amount": {
                    "type": "integer",
                    "description": "Jumlah Robux yang ingin dibeli (angka bulat, misal 500 atau 1500).",
                },
                "method": {
                    "type": "string",
                    "description": "Metode pembelian: 'group' (Instant Group), 'gamepass', 'gig', atau 'send'.",
                    "enum": ["group", "gamepass", "gig", "send"],
                },
                "roblox_username": {
                    "type": "string",
                    "description": "Username akun Roblox tujuan.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "confirm_and_create_order",
        "description": (
            "Konfirmasi draft order yang sudah benar, buat order resmi MedusaBlox (EXT-XXXXXXXX), "
            "dan langsung terbitkan gambar QRIS dinamis ke channel ticket. "
            "Panggil segera setelah customer mengonfirmasi pesanan benar/lanjut bayar atau meminta QRIS baru pasca revisi."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "check_stock",
        "description": "Mengecek stok Robux live (Gamepass, Instant Group, Via Username) dan rate resmi per 1.000 Robux.",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "check_roblox_eligibility",
        "description": "Mengecek apakah username Roblox sudah valid dan memenuhi syarat minimal hari join group untuk Instant Group.",
        "parameters": {
            "type": "object",
            "properties": {
                "username": {
                    "type": "string",
                    "description": "Username Roblox yang akan dicek.",
                },
            },
            "required": ["username"],
        },
    },
    {
        "name": "escalate_to_human",
        "description": (
            "Meneruskan ticket ke Admin manusia dan menjeda AI. Gunakan jika customer minta nego/diskon, "
            "komplain, refund, ingin ubah nominal setelah transfer, atau butuh bantuan di luar prosedur standar."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Alasan singkat eskalasi ke admin.",
                },
            },
            "required": ["reason"],
        },
    },
]


async def execute_tool(
    name: str,
    arguments: dict[str, Any],
    bot,
    channel: discord.TextChannel,
    ticket: dict,
) -> dict:
    store = get_ticket_store()
    args = arguments if isinstance(arguments, dict) else {}

    if name == "update_order_draft":
        draft = await store.get_draft(channel.id) or {}
        if int(draft.get("is_locked") or 0) == 1:
            await escalate_ticket(
                bot,
                channel,
                reason="Customer meminta perubahan order setelah bukti pembayaran diunggah",
                notify_customer=False,
            )
            return {
                "ok": False,
                "error": "ORDER_LOCKED_AFTER_PAYMENT",
                "message": "Draft sudah dikunci karena bukti bayar sudah masuk. Ticket sudah dieskalasi ke admin.",
            }

        prev_amount = draft.get("robux_amount")
        prev_method = draft.get("method")
        prev_rev = int(draft.get("revision_no") or 0)

        new_amount = args.get("robux_amount")
        if new_amount is not None:
            try:
                new_amount = int(new_amount)
            except (TypeError, ValueError):
                new_amount = None
        final_amount = new_amount if (new_amount is not None and new_amount > 0) else prev_amount

        raw_method = args.get("method")
        norm_method = normalize_order_method(raw_method) if raw_method else None
        final_method = norm_method or prev_method

        raw_username = args.get("roblox_username")
        clean_username = sanitize_roblox_username(str(raw_username)) if raw_username else None
        final_username = clean_username or draft.get("roblox_username")

        updates: dict[str, Any] = {}
        if final_username:
            updates["roblox_username"] = final_username
        if final_method:
            updates["method"] = final_method
        if final_amount:
            updates["robux_amount"] = int(final_amount)

        nominal_or_method_changed = (
            (final_amount is not None and final_amount != prev_amount)
            or (final_method is not None and final_method != prev_method)
        )

        quote = None
        qris_superseded = False
        if final_amount and final_method:
            quote = compute_deterministic_quote(final_method, int(final_amount))
            if not quote.get("ok"):
                return quote

            new_rev = (prev_rev + 1) if (nominal_or_method_changed or prev_rev == 0) else prev_rev
            if nominal_or_method_changed and draft.get("qris_status") == "ACTIVE":
                await supersede_previous_qris_message(channel, draft, new_rev)
                updates["qris_status"] = "SUPERSEDED"
                qris_superseded = True

            updates.update(
                {
                    "revision_no": new_rev,
                    "unit_rate": quote["unit_rate"],
                    "subtotal_idr": quote["subtotal_idr"],
                    "admin_fee_idr": quote["admin_fee_idr"],
                    "total_idr": quote["total_idr"],
                    "order_number": None,
                    "order_url": None,
                }
            )
            await store.update_ticket(channel.id, status="QUOTED")
        else:
            await store.update_ticket(channel.id, status="COLLECTING")

        updated_draft = await store.upsert_draft(channel.id, **updates)
        missing = get_missing_draft_slots(updated_draft)

        return {
            "ok": True,
            "revision_no": int(updated_draft.get("revision_no") or 0),
            "qris_superseded": qris_superseded,
            "needs_new_qris": bool(qris_superseded and not missing),
            "draft": {
                "roblox_username": updated_draft.get("roblox_username"),
                "method": updated_draft.get("method"),
                "method_label": CALC_TYPE_LABELS.get(updated_draft.get("method"), updated_draft.get("method")),
                "robux_amount": updated_draft.get("robux_amount"),
                "subtotal_idr": updated_draft.get("subtotal_idr"),
                "subtotal_formatted": format_rupiah(int(updated_draft["subtotal_idr"])) if updated_draft.get("subtotal_idr") else None,
                "admin_fee_idr": updated_draft.get("admin_fee_idr"),
                "admin_fee_formatted": format_rupiah(int(updated_draft["admin_fee_idr"])) if updated_draft.get("admin_fee_idr") else None,
                "total_idr": updated_draft.get("total_idr"),
                "total_formatted": format_rupiah(int(updated_draft["total_idr"])) if updated_draft.get("total_idr") else None,
                "qris_status": updated_draft.get("qris_status"),
            },
            "missing_slots": missing,
            "stock_warning": quote.get("stock_warning") if quote else None,
        }

    if name in ("confirm_and_create_order", "generate_qris_payment"):
        return await confirm_and_create_ticket_order(bot, channel, channel.guild)

    if name == "check_stock":
        stock = load_stock_info()
        rates = get_calc_rates()
        min_robux = get_calc_min_robux()
        return {
            "ok": True,
            "min_robux": min_robux,
            "stock": {
                "gamepass": format_robux_amount(int(stock.get("gamepass", 0))),
                "group_payout": format_robux_amount(int(stock.get("group_payout", 0))),
                "via_username": format_robux_amount(int(stock.get("via_username", 0))),
            },
            "rates_per_1000_robux": {
                CALC_TYPE_LABELS.get(k, k): format_rupiah(int(v)) for k, v in rates.items()
            },
        }

    if name == "check_roblox_eligibility":
        raw_user = str(args.get("username") or "").strip()
        clean_user = sanitize_roblox_username(raw_user)
        if not clean_user:
            return {"ok": False, "message": "Username Roblox tidak valid."}

        session = getattr(bot, "http_session", None)
        if session is None:
            return {"ok": False, "message": "HTTP session bot belum siap."}

        try:
            user_obj = await lookup_roblox_user(session, clean_user)
            if not user_obj:
                return {"ok": False, "exists": False, "message": f"Username Roblox `{clean_user}` tidak ditemukan."}

            user_id = int(user_obj["id"])
            groups = get_configured_roblox_groups("community")
            now_utc = datetime.now(timezone.utc)
            eligible_groups = []
            pending_groups = []

            for grp in groups[:6]:
                gid = str(grp["group_id"])
                min_days = int(grp.get("min_days", 3))
                membership = await get_group_membership(session, gid, user_id)
                if not membership:
                    continue
                create_time_str = membership.get("createTime")
                if not create_time_str:
                    continue
                joined_dt = datetime.fromisoformat(create_time_str.replace("Z", "+00:00"))
                available_at = joined_dt + timedelta(days=min_days)
                g_name = grp.get("name") or f"Group {gid}"
                if now_utc >= available_at:
                    eligible_groups.append(g_name)
                else:
                    pending_groups.append(f"{g_name} ({format_remaining_time(available_at, now_utc)})")

            return {
                "ok": True,
                "exists": True,
                "username": user_obj.get("name", clean_user),
                "user_id": user_id,
                "eligible_for_instant_group": len(eligible_groups) > 0,
                "eligible_groups": eligible_groups,
                "pending_groups": pending_groups,
            }
        except Exception as e:
            return {"ok": False, "message": f"Gagal mengecek Roblox API saat ini: {e}"}

    if name == "escalate_to_human":
        reason = str(args.get("reason") or "Butuh bantuan admin").strip()[:240]
        await escalate_ticket(bot, channel, reason=reason, notify_customer=False)
        return {
            "ok": True,
            "escalated": True,
            "message": "Admin sudah di-ping dan AI akan dijeda setelah balasan penutup ini.",
        }

    return {"ok": False, "error": "UNKNOWN_TOOL", "message": f"Tool `{name}` tidak dikenal."}
