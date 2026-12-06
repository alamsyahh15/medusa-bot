from typing import Any

import discord

from ..config import get_calc_min_robux, get_calc_rates
from ..helpers import extract_gamepass_id, format_rupiah, sanitize_roblox_username
from ..remote_sync import fetch_in_stock_limited_items
from ..stock import format_robux_amount, load_stock_info
from ..tickets.manager import (
    SELF_ORDER_METHOD_LABELS,
    SELF_ORDER_METHODS,
    check_username_commun_eligibility,
    compute_deterministic_quote,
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
        "description": (
            "Simpan atau ubah draft order Robux secara deterministik (jumlah Robux ATAU budget IDR, metode, atau username Roblox). "
            "Wajib dipanggil setiap kali customer menyebut atau merevisi order. "
            "Jika method='group', otomatis mengecek eligibility Via Commun; jika tidak eligible akan menyarankan switch ke 'send' (Via Username)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "robux_amount": {
                    "type": "integer",
                    "description": "Jumlah Robux yang ingin dibeli (angka bulat, misal 500 atau 1500).",
                },
                "budget_idr": {
                    "type": "integer",
                    "description": "Budget dalam Rupiah (IDR) jika customer menyebut nominal rupiah (misal 50000 untuk 50rb).",
                },
                "method": {
                    "type": "string",
                    "description": "Metode pembelian: 'group' (Via Commun / Group Payout), 'send' (Via Username / Send), atau 'gamepass'.",
                    "enum": ["group", "send", "gamepass"],
                },
                "roblox_username": {
                    "type": "string",
                    "description": "Username akun Roblox tujuan.",
                },
                "gamepass_input": {
                    "type": "string",
                    "description": "Link atau ID Gamepass Roblox jika metode adalah 'gamepass' (contoh: 'https://www.roblox.com/game-pass/123456' atau '123456').",
                },
            },
            "required": [],
        },
    },
    {
        "name": "confirm_and_create_order",
        "description": (
            "Konfirmasi draft order yang sudah benar, buat order resmi MedusaBlox (EXT-XXXXXXXX), "
            "dan langsung terbitkan gambar QRIS dinamis ke channel ticket."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "check_stock",
        "description": "Mengecek stok Robux live (Via Commun, Via Send, Gamepass) dan rate resmi per 1.000 Robux.",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "check_roblox_eligibility",
        "description": "Mengecek apakah username Roblox valid dan eligible untuk Via Commun / Group Payout.",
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
        "name": "check_limited_items",
        "description": (
            "Mengecek daftar Limited Item Roblox yang sedang IN STOCK di MedusaBlox beserta harga jualnya (jika tersedia). "
            "Wajib dipanggil setiap kali customer bertanya tentang stok atau ketersediaan Limited Item."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Kata kunci nama item atau asset ID untuk filter pencarian (kosongkan untuk melihat semua item in-stock).",
                },
            },
            "required": [],
        },
    },
    {
        "name": "escalate_to_human",
        "description": (
            "Meneruskan ticket ke Admin/Support manusia dan menjeda AI. Gunakan untuk pembelian/nego Limited Item, "
            "diskon, komplain, refund, kendala transfer, atau permintaan di luar prosedur standar."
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
        new_amount = args.get("robux_amount")
        final_amount = prev_amount
        conversion_note = None

        if budget_idr is not None:
            try:
                budget_val = int(budget_idr)
            except (TypeError, ValueError):
                budget_val = 0
            if budget_val > 0 and final_method in SELF_ORDER_METHODS:
                quote_idr = compute_quote_from_user_input(final_method, str(budget_val), "idr")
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

        nominal_or_method_changed = (
            (final_amount is not None and final_amount != prev_amount)
            or (final_method is not None and final_method != prev_method)
        )

        quote = None
        qris_superseded = False
        if final_amount and final_method in SELF_ORDER_METHODS:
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

            if final_method == "group" and updates.get("eligibility_status") == "NOT_ELIGIBLE":
                send_q = compute_deterministic_quote("send", int(final_amount))
                if send_q.get("ok"):
                    fallback_send_quote = {
                        "method": "send",
                        "method_label": SELF_ORDER_METHOD_LABELS["send"],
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
                compute_deterministic_quote("send", int(draft["robux_amount"]))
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
        return await confirm_and_create_ticket_order(bot, channel, channel.guild)

    if name == "check_stock":
        stock = load_stock_info()
        rates = get_calc_rates()
        min_robux = get_calc_min_robux()
        return {
            "ok": True,
            "min_robux": min_robux,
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
        for it in filtered[:20]:
            sell_price = it.get("sell_price")
            formatted.append(
                {
                    "item_name": it.get("item_name"),
                    "roblox_asset_id": it.get("roblox_asset_id"),
                    "sell_price_idr": format_rupiah(int(sell_price)) if sell_price else "Tanya Admin",
                    "status": "in_stock",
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
