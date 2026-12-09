from typing import Any

import discord

from ..config import get_bulk_discount_config, get_calc_min_robux, get_calc_rates, get_server_tag_discount_config
from ..helpers import extract_gamepass_id, format_discount_percent, format_rupiah, sanitize_roblox_username
from ..remote_sync import fetch_in_stock_limited_items
from ..stock import format_robux_amount, load_stock_info
from ..tickets.manager import (
    SELF_ORDER_METHOD_LABELS,
    SELF_ORDER_METHODS,
    check_username_commun_eligibility,
    cleanup_superseded_order_messages,
    compute_deterministic_quote,
    compute_exact_budget_quote,
    compute_gamepass_price_with_tax,
    compute_quote_from_user_input,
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
        "description": "Ubah draft order Robux (Robux/budget IDR, metode, username, atau Gamepass) & cek eligibility Via Commun otomatis.",
        "parameters": {
            "type": "object",
            "properties": {
                "robux_amount": {"type": "integer", "description": "Jumlah Robux bulat (mis. 500)."},
                "budget_idr": {"type": "integer", "description": "Budget Rupiah jika user sebut IDR (mis. 45000)."},
                "exact_budget": {
                    "type": "boolean",
                    "description": "Set true HANYA jika customer bilang uangnya pas / ingin bayar pas sesuai budget_idr termasuk biaya admin QRIS (contoh: uang pas 45k).",
                },
                "method": {
                    "type": "string",
                    "description": "group (Via Commun), send (Via Username), atau gamepass.",
                    "enum": ["group", "send", "gamepass"],
                },
                "roblox_username": {"type": "string", "description": "Username Roblox tujuan."},
                "gamepass_input": {"type": "string", "description": "Link atau ID Gamepass Roblox."},
            },
            "required": [],
        },
    },
    {
        "name": "confirm_and_create_order",
        "description": "Konfirmasi draft lengkap, buat order resmi, dan kirim pilihan / instruksi pembayaran (QRIS Indonesia, QRIS Luar Negeri, atau Transfer Bank khusus >= Rp 1.000.000).",
        "parameters": {
            "type": "object",
            "properties": {
                "payment_method": {
                    "type": "string",
                    "description": "Opsional: 'qris_indonesia', 'qris_luar_negeri', atau 'bank' (Transfer Bank BCA/BRI/SeaBank khusus >= Rp 1.000.000). Kosongkan jika customer belum memilih.",
                    "enum": ["qris_indonesia", "qris_luar_negeri", "bank"],
                },
            },
            "required": [],
        },
    },
    {
        "name": "check_stock",
        "description": "Cek stok Robux live & rate resmi per 1.000 Robux.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "check_roblox_eligibility",
        "description": "Cek validitas username Roblox & eligibility Via Commun.",
        "parameters": {
            "type": "object",
            "properties": {"username": {"type": "string", "description": "Username Roblox."}},
            "required": ["username"],
        },
    },
    {
        "name": "check_limited_items",
        "description": "Cek daftar Limited Item in-stock MedusaBlox & harga jualnya.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "Filter nama item/asset ID (opsional)."}},
            "required": [],
        },
    },
    {
        "name": "escalate_to_human",
        "description": "Teruskan ke Admin & jeda AI (beli/nego Limited, diskon, komplain, refund, kendala transfer).",
        "parameters": {
            "type": "object",
            "properties": {"reason": {"type": "string", "description": "Alasan singkat eskalasi."}},
            "required": ["reason"],
        },
    },
]

_ORDER_TOOL_NAMES = {
    "update_order_draft",
    "confirm_and_create_order",
    "check_stock",
    "check_roblox_eligibility",
    "escalate_to_human",
}
_SUPPORT_TOOL_NAMES = {
    "check_limited_items",
    "check_stock",
    "check_roblox_eligibility",
    "escalate_to_human",
}

ORDER_TOOL_DEFINITIONS: list[dict] = [t for t in TOOL_DEFINITIONS if t["name"] in _ORDER_TOOL_NAMES]
SUPPORT_TOOL_DEFINITIONS: list[dict] = [t for t in TOOL_DEFINITIONS if t["name"] in _SUPPORT_TOOL_NAMES]


def get_tool_definitions(ticket_type: str) -> list[dict]:
    """Returns a stable, ticket-type-scoped tool list to save schema tokens while preserving prompt cache."""
    if str(ticket_type or "").lower() == "support":
        return SUPPORT_TOOL_DEFINITIONS
    return ORDER_TOOL_DEFINITIONS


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

        raw_method = args.get("method")
        norm_method = normalize_order_method(raw_method) if raw_method else None
        final_method = norm_method or prev_method

        raw_username = args.get("roblox_username")
        clean_username = sanitize_roblox_username(str(raw_username)) if raw_username else None
        final_username = clean_username or draft.get("roblox_username")

        raw_gamepass = args.get("gamepass_input")
        parsed_gamepass_id = extract_gamepass_id(str(raw_gamepass)) if raw_gamepass else None
        final_gamepass_id = (
            parsed_gamepass_id or draft.get("gamepass_id")
            if final_method == "gamepass"
            else None
        )

        budget_idr = args.get("budget_idr")
        exact_budget = bool(args.get("exact_budget"))
        new_amount = args.get("robux_amount")
        final_amount = prev_amount
        conversion_note = None
        exact_quote = None
        budget_val = 0
        has_server_tag = bool(draft.get("has_server_tag"))

        if budget_idr is not None:
            try:
                budget_val = int(budget_idr)
            except (TypeError, ValueError):
                budget_val = 0
            if budget_val > 0 and final_method in SELF_ORDER_METHODS:
                if exact_budget:
                    exact_quote = compute_exact_budget_quote(
                        final_method,
                        budget_val,
                        has_server_tag=has_server_tag,
                    )
                    if not exact_quote.get("ok"):
                        return exact_quote
                    final_amount = int(exact_quote["robux_amount"])
                    conversion_note = exact_quote.get("conversion_note")
                else:
                    quote_idr = compute_quote_from_user_input(
                        final_method,
                        str(budget_val),
                        "idr",
                        has_server_tag=has_server_tag,
                    )
                    if not quote_idr.get("ok"):
                        return quote_idr
                    final_amount = int(quote_idr["robux_amount"])
                    conversion_note = quote_idr.get("conversion_note")
        elif new_amount is not None:
            try:
                parsed_amt = int(new_amount)
                if parsed_amt > 0:
                    final_amount = parsed_amt
            except (TypeError, ValueError):
                pass

        updates: dict[str, Any] = {}
        if final_username:
            updates["roblox_username"] = final_username
        if final_method:
            updates["method"] = final_method
        if final_amount:
            updates["robux_amount"] = int(final_amount)
        if final_method == "gamepass":
            if final_gamepass_id:
                updates["gamepass_id"] = final_gamepass_id
        elif raw_method:
            updates["gamepass_id"] = None

        # Auto-check Via Commun eligibility whenever method is 'group' (or username changed)
        elig_info = None
        fallback_send_quote = None
        if final_username and (final_method == "group" or clean_username):
            elig_info = await check_username_commun_eligibility(getattr(bot, "http_session", None), final_username)
            if elig_info.get("checked"):
                updates["eligibility_status"] = "ELIGIBLE" if elig_info.get("eligible") else "NOT_ELIGIBLE"
                updates["eligibility_note"] = elig_info.get("summary")

        quote = None
        qris_superseded = False
        if final_amount and final_method in SELF_ORDER_METHODS:
            quote = (
                exact_quote
                if exact_quote is not None
                else compute_deterministic_quote(final_method, int(final_amount), has_server_tag=has_server_tag)
            )
            if not quote.get("ok"):
                return quote

            nominal_or_method_changed = (
                (final_amount is not None and final_amount != prev_amount)
                or (final_method is not None and final_method != prev_method)
                or (quote["total_idr"] != draft.get("total_idr"))
            )

            new_rev = (prev_rev + 1) if (nominal_or_method_changed or prev_rev == 0) else prev_rev
            if nominal_or_method_changed:
                was_active = draft.get("qris_status") == "ACTIVE"
                await cleanup_superseded_order_messages(
                    channel,
                    draft,
                    new_rev,
                    delete_qris=True,
                    delete_choice=True,
                    delete_revision=True,
                    strip_welcome_summary=True,
                )
                updates["qris_message_id"] = None
                updates["payment_choice_message_id"] = None
                updates["revision_message_id"] = None
                updates["qris_status"] = "NONE"
                qris_superseded = was_active

            updates.update(
                {
                    "revision_no": new_rev,
                    "unit_rate": quote["unit_rate"],
                    "base_subtotal_idr": quote.get("base_subtotal_idr"),
                    "discount_percent": quote.get("discount_percent"),
                    "discount_idr": quote.get("discount_idr"),
                    "rate_note": quote.get("rate_note"),
                    "subtotal_idr": quote["subtotal_idr"],
                    "admin_fee_idr": quote["admin_fee_idr"],
                    "total_idr": quote["total_idr"],
                    "payment_method": None,
                    "order_number": None,
                    "order_url": None,
                }
            )
            await store.update_ticket(channel.id, status="QUOTED")

            if final_method == "group" and updates.get("eligibility_status") == "NOT_ELIGIBLE":
                send_q = (
                    compute_exact_budget_quote("send", budget_val, has_server_tag=has_server_tag)
                    if (exact_budget and budget_val > 0)
                    else compute_deterministic_quote("send", int(final_amount), has_server_tag=has_server_tag)
                )
                if send_q.get("ok"):
                    fallback_send_quote = {
                        "method": "send",
                        "method_label": SELF_ORDER_METHOD_LABELS["send"],
                        "robux_amount": send_q["robux_amount"],
                        "subtotal_formatted": format_rupiah(send_q["subtotal_idr"]),
                        "admin_fee_formatted": format_rupiah(send_q["admin_fee_idr"]),
                        "total_formatted": format_rupiah(send_q["total_idr"]),
                    }
        else:
            await store.update_ticket(channel.id, status="COLLECTING")

        updated_draft = await store.upsert_draft(channel.id, **updates)
        missing = get_missing_draft_slots(updated_draft)

        gp_price = (
            compute_gamepass_price_with_tax(int(updated_draft["robux_amount"]))
            if updated_draft.get("method") == "gamepass" and updated_draft.get("robux_amount")
            else None
        )

        return {
            "ok": True,
            "revision_no": int(updated_draft.get("revision_no") or 0),
            "qris_superseded": qris_superseded,
            "conversion_note": conversion_note,
            "eligibility": elig_info,
            "must_confirm_switch_to_send": bool(
                updated_draft.get("method") == "group"
                and updated_draft.get("eligibility_status") == "NOT_ELIGIBLE"
            ),
            "fallback_send_quote": fallback_send_quote,
            "gamepass_price_to_set": gp_price,
            "draft": {
                "roblox_username": updated_draft.get("roblox_username"),
                "method": updated_draft.get("method"),
                "method_label": SELF_ORDER_METHOD_LABELS.get(updated_draft.get("method"), updated_draft.get("method")),
                "robux_amount": updated_draft.get("robux_amount"),
                "gamepass_id": updated_draft.get("gamepass_id"),
                "base_subtotal_formatted": (
                    format_rupiah(int(updated_draft["base_subtotal_idr"]))
                    if updated_draft.get("discount_idr") and updated_draft.get("base_subtotal_idr")
                    else None
                ),
                "discount_percent": updated_draft.get("discount_percent") if updated_draft.get("discount_idr") else 0,
                "discount_formatted": (
                    format_rupiah(int(updated_draft["discount_idr"]))
                    if updated_draft.get("discount_idr")
                    else None
                ),
                "subtotal_formatted": format_rupiah(int(updated_draft["subtotal_idr"])) if updated_draft.get("subtotal_idr") else None,
                "admin_fee_formatted": format_rupiah(int(updated_draft["admin_fee_idr"])) if updated_draft.get("admin_fee_idr") else None,
                "total_formatted": format_rupiah(int(updated_draft["total_idr"])) if updated_draft.get("total_idr") else None,
                "eligibility_status": updated_draft.get("eligibility_status"),
                "qris_status": updated_draft.get("qris_status"),
            },
            "missing_slots": missing,
            "stock_warning": quote.get("stock_warning") if quote else None,
        }

    if name in ("confirm_and_create_order", "generate_qris_payment"):
        draft = await store.get_draft(channel.id) or {}
        if draft.get("method") == "group" and draft.get("eligibility_status") == "NOT_ELIGIBLE":
            send_q = (
                compute_deterministic_quote(
                    "send",
                    int(draft["robux_amount"]),
                    has_server_tag=bool(draft.get("has_server_tag")),
                )
                if draft.get("robux_amount")
                else None
            )
            return {
                "ok": False,
                "error": "NOT_ELIGIBLE_FOR_COMMUN",
                "message": (
                    "Akun belum eligible Via Commun. Informasikan bahwa saat ini hanya bisa top up Via Username (Via Send), "
                    "minta konfirmasi customer, lalu panggil update_order_draft(method='send') sebelum confirm_and_create_order."
                ),
                "fallback_send_total": format_rupiah(send_q["total_idr"]) if send_q and send_q.get("ok") else None,
            }
        return await confirm_and_create_ticket_order(
            bot,
            channel,
            channel.guild,
            payment_method=args.get("payment_method"),
        )

    if name == "check_stock":
        stock = load_stock_info()
        rates = get_calc_rates()
        min_robux = get_calc_min_robux()
        disc = get_bulk_discount_config()
        tag_disc = get_server_tag_discount_config()
        return {
            "ok": True,
            "min_robux": min_robux,
            "bulk_discount": {
                "enabled": bool(disc.get("enabled")),
                "min_robux": int(disc.get("min_robux", 10000)),
                "discount_percent": float(disc.get("discount_percent", 0)),
                "summary": (
                    f"Promo khusus Discord: pembelian >= {format_robux_amount(int(disc.get('min_robux', 10000)))} Robux "
                    f"otomatis dapat diskon {format_discount_percent(float(disc.get('discount_percent', 0)))}%."
                    if disc.get("enabled") and float(disc.get("discount_percent") or 0) > 0
                    else "Diskon bulk sedang tidak aktif."
                ),
            },
            "server_tag_discount": {
                "enabled": bool(tag_disc.get("enabled")),
                "min_robux": int(tag_disc.get("min_robux", 1000)),
                "discount_percent": float(tag_disc.get("discount_percent", 0)),
                "stack_with_bulk": bool(tag_disc.get("stack_with_bulk", False)),
                "summary": (
                    f"Benefit Server Tag 'Anak Medusa' (MDS): pembelian >= {format_robux_amount(int(tag_disc.get('min_robux', 1000)))} Robux "
                    f"otomatis dapat diskon {format_discount_percent(float(tag_disc.get('discount_percent', 0)))}%."
                    if tag_disc.get("enabled") and float(tag_disc.get("discount_percent") or 0) > 0
                    else "Diskon Server Tag sedang tidak aktif."
                ),
            },
            "stock": {
                "via_commun_group": format_robux_amount(int(stock.get("group_payout", 0))),
                "via_send_username": format_robux_amount(int(stock.get("via_username", 0))),
                "gamepass": format_robux_amount(int(stock.get("gamepass", 0))),
            },
            "rates_per_1000_robux": {
                SELF_ORDER_METHOD_LABELS[k]: format_rupiah(int(rates.get(k, 0)))
                for k in SELF_ORDER_METHODS
            },
        }

    if name == "check_roblox_eligibility":
        raw_user = str(args.get("username") or "").strip()
        clean_user = sanitize_roblox_username(raw_user)
        if not clean_user:
            return {"ok": False, "message": "Username Roblox tidak valid."}
        return await check_username_commun_eligibility(getattr(bot, "http_session", None), clean_user)

    if name == "check_limited_items":
        query = str(args.get("query") or "").strip().lower()
        ok, items = await fetch_in_stock_limited_items(getattr(bot, "http_session", None))
        if not ok and not items:
            return {
                "ok": False,
                "message": "Data stok Limited Item sementara tidak dapat diakses dari server web. Arahkan customer klik Panggil Admin.",
            }

        filtered = items
        if query:
            tokens = [t for t in query.split() if t]
            filtered = [
                it
                for it in items
                if all(
                    t in str(it.get("item_name") or "").lower()
                    or t in str(it.get("roblox_asset_id") or "").lower()
                    for t in tokens
                )
            ]

        formatted = []
        for it in filtered[:12]:
            sell_price = it.get("sell_price")
            formatted.append(
                {
                    "name": it.get("item_name"),
                    "id": it.get("roblox_asset_id"),
                    "price_idr": format_rupiah(int(sell_price)) if sell_price else "Tanya Admin",
                }
            )

        return {
            "ok": True,
            "query": query or None,
            "total_in_stock_all": len(items),
            "matched_count": len(filtered),
            "items": formatted,
            "note": (
                "Stok ditemukan. Jika customer ingin membeli atau nego Limited Item, panggil escalate_to_human."
                if formatted
                else "Item tidak ditemukan di daftar in-stock saat ini."
            ),
        }

    if name == "escalate_to_human":
        reason = str(args.get("reason") or "Butuh bantuan admin").strip()[:240]
        await escalate_ticket(bot, channel, reason=reason, notify_customer=False)
        return {
            "ok": True,
            "escalated": True,
            "message": "Admin/Support sudah di-ping dan AI akan dijeda setelah balasan penutup ini.",
        }

    return {"ok": False, "error": "UNKNOWN_TOOL", "message": f"Tool `{name}` tidak dikenal."}
