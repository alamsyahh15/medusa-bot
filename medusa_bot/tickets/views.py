from typing import Optional

import discord

from ..config import (
    BANK_TRANSFER_ACCOUNTS,
    CALC_RATES,
    get_calc_rates,
    get_ticket_ai_config,
)
from ..helpers import (
    extract_gamepass_id,
    extract_modal_attachment,
    extract_modal_values,
    format_rupiah,
    get_message_image_url,
    log_debug,
    sanitize_roblox_username,
)
from ..remote_sync import fetch_in_stock_limited_items
from ..server_tag import check_member_has_server_tag
from ..stock import format_robux_amount, load_stock_info
from .manager import (
    CHAT_PROOF_CONFIRM_PREFIX,
    CHAT_PROOF_IGNORE_PREFIX,
    build_draft_summary_embed,
    check_username_commun_eligibility,
    cleanup_superseded_order_messages,
    close_ticket_channel,
    complete_ticket_order,
    compute_deterministic_quote,
    compute_gamepass_price_with_tax,
    compute_quote_from_user_input,
    confirm_and_create_ticket_order,
    create_support_ticket_channel,
    create_ticket_channel,
    escalate_ticket,
    format_price_breakdown_lines,
    handle_proof_upload_from_url,
    is_staff_member,
    normalize_order_method,
    supersede_previous_qris_message,
)
from .store import get_ticket_store

MODAL_OPEN_TICKET_ID = "medusa_modal:open_ticket"
MODAL_REVISE_TICKET_ID = "medusa_modal:revise_ticket"
MODAL_OPEN_SUPPORT_ID = "medusa_modal:open_support"
MODAL_TICKET_PROOF_ID = "medusa_modal:ticket_upload_proof"


def _format_rate_k(rate_per_1k: int) -> str:
    if rate_per_1k % 1000 == 0:
        return f"{rate_per_1k // 1000}K"
    return f"{rate_per_1k / 1000:.1f}K"


async def open_ticket_order_modal(
    bot,
    interaction: discord.Interaction,
    custom_id: str = MODAL_OPEN_TICKET_ID,
    title: str = "Order Robux — MedusaBlox",
    defaults: Optional[dict] = None,
) -> None:
    defaults = defaults or {}
    rates = get_calc_rates()
    g_rate = _format_rate_k(int(rates.get("group", CALC_RATES["group"])))
    s_rate = _format_rate_k(int(rates.get("send", CALC_RATES["send"])))
    gp_rate = _format_rate_k(int(rates.get("gamepass", CALC_RATES["gamepass"])))

    default_username = str(defaults.get("roblox_username") or "").strip()
    default_amount = str(defaults.get("robux_amount") or "").strip()
    default_method = str(defaults.get("method") or "").strip().lower()
    default_gamepass_id = str(defaults.get("gamepass_id") or "").strip()

    method_options = [
        {
            "label": "Via Commun / Group Payout",
            "value": "group",
            "description": f"Rate {g_rate} / 1K Robux A/T (Auto cek eligibility)",
            "emoji": {"name": "⚡"},
            **({"default": True} if default_method == "group" else {}),
        },
        {
            "label": "Via Send (Via Username)",
            "value": "send",
            "description": f"Rate {s_rate} / 1K Robux A/T",
            "emoji": {"name": "✈️"},
            **({"default": True} if default_method == "send" else {}),
        },
        {
            "label": "Gamepass",
            "value": "gamepass",
            "description": f"Rate {gp_rate} / 1K Robux A/T",
            "emoji": {"name": "🎮"},
            **({"default": True} if default_method == "gamepass" else {}),
        },
    ]

    username_comp: dict = {
        "type": 4,
        "custom_id": "roblox_username",
        "style": 1,
        "placeholder": "Sebas57chan",
        "required": True,
        "min_length": 2,
        "max_length": 40,
    }
    if default_username:
        username_comp["value"] = default_username

    amount_comp: dict = {
        "type": 4,
        "custom_id": "amount",
        "style": 1,
        "placeholder": "1000rbx atau 50rb / 50000",
        "required": True,
        "min_length": 1,
        "max_length": 32,
    }
    if default_amount:
        amount_comp["value"] = default_amount

    gamepass_comp: dict = {
        "type": 4,
        "custom_id": "gamepass_input",
        "style": 1,
        "placeholder": "https://roblox.com/game-pass/123456 atau 123456",
        "required": False,
        "max_length": 180,
    }
    if default_gamepass_id:
        gamepass_comp["value"] = default_gamepass_id

    route = discord.http.Route(
        "POST",
        "/interactions/{interaction_id}/{interaction_token}/callback",
        interaction_id=interaction.id,
        interaction_token=interaction.token,
    )

    modal_v2_payload = {
        "type": 9,
        "data": {
            "custom_id": custom_id,
            "title": title[:45],
            "components": [
                {
                    "type": 18,
                    "label": "Username Roblox",
                    "component": username_comp,
                },
                {
                    "type": 18,
                    "label": "Nominal (Robux atau IDR)",
                    "description": "Bisa isi Robux (misal 1000rbx) atau Rupiah (misal 50rb / 50000)",
                    "component": amount_comp,
                },
                {
                    "type": 18,
                    "label": "Satuan Nominal",
                    "component": {
                        "type": 3,
                        "custom_id": "currency",
                        "placeholder": "Pilih Robux atau IDR...",
                        "min_values": 1,
                        "max_values": 1,
                        "required": True,
                        "options": [
                            {
                                "label": "Robux (Hitung ke Rupiah)",
                                "value": "robux",
                                "description": "Nominal di atas adalah jumlah Robux",
                                "emoji": {"name": "💎"},
                                "default": True,
                            },
                            {
                                "label": "IDR / Rupiah (Konversi ke Robux)",
                                "value": "idr",
                                "description": "Nominal di atas adalah budget Rupiah kamu",
                                "emoji": {"name": "💵"},
                            },
                        ],
                    },
                },
                {
                    "type": 18,
                    "label": "Method",
                    "component": {
                        "type": 3,
                        "custom_id": "method",
                        "placeholder": "Pilih Method (Via Commun, Via Send, Gamepass)",
                        "min_values": 1,
                        "max_values": 1,
                        "required": True,
                        "options": method_options,
                    },
                },
                {
                    "type": 18,
                    "label": "Link / ID Gamepass (Khusus Gamepass)",
                    "description": "Opsional — kosongkan jika belum buat (bot hitung harga pajak 30% otomatis)",
                    "component": gamepass_comp,
                },
            ],
        },
    }

    try:
        await bot.http.request(route, json=modal_v2_payload)
    except Exception as e:
        log_debug("ticket.modal_v2_fallback", error=str(e))
        fallback_payload = {
            "type": 9,
            "data": {
                "custom_id": custom_id,
                "title": title[:45],
                "components": [
                    {
                        "type": 1,
                        "components": [
                            {
                                "type": 4,
                                "custom_id": "roblox_username",
                                "label": "Username Roblox",
                                "style": 1,
                                "placeholder": "Sebas57chan",
                                "required": True,
                                **({"value": default_username} if default_username else {}),
                            }
                        ],
                    },
                    {
                        "type": 1,
                        "components": [
                            {
                                "type": 4,
                                "custom_id": "amount",
                                "label": "Nominal (contoh: 1000rbx atau 50rb)",
                                "style": 1,
                                "placeholder": "1000rbx atau 50rb",
                                "required": True,
                                **({"value": default_amount} if default_amount else {}),
                            }
                        ],
                    },
                    {
                        "type": 1,
                        "components": [
                            {
                                "type": 4,
                                "custom_id": "method",
                                "label": "Method (Via Commun / Via Send / Gamepass)",
                                "style": 1,
                                "placeholder": "Group / Send / Gamepass",
                                "required": True,
                                **({"value": default_method or "group"}),
                            }
                        ],
                    },
                    {
                        "type": 1,
                        "components": [
                            {
                                "type": 4,
                                "custom_id": "gamepass_input",
                                "label": "Link / ID Gamepass (Khusus Gamepass, opsional)",
                                "style": 1,
                                "placeholder": "https://roblox.com/game-pass/123456 atau 123456",
                                "required": False,
                                **({"value": default_gamepass_id} if default_gamepass_id else {}),
                            }
                        ],
                    },
                ],
            },
        }
        await bot.http.request(route, json=fallback_payload)


async def open_support_ticket_modal(bot, interaction: discord.Interaction) -> None:
    route = discord.http.Route(
        "POST",
        "/interactions/{interaction_id}/{interaction_token}/callback",
        interaction_id=interaction.id,
        interaction_token=interaction.token,
    )
    modal_v2_payload = {
        "type": 9,
        "data": {
            "custom_id": MODAL_OPEN_SUPPORT_ID,
            "title": "Support & Tanya Limited Item",
            "components": [
                {
                    "type": 18,
                    "label": "Topik Bantuan",
                    "component": {
                        "type": 3,
                        "custom_id": "topic",
                        "placeholder": "Pilih topik pertanyaan...",
                        "min_values": 1,
                        "max_values": 1,
                        "required": True,
                        "options": [
                            {
                                "label": "Tanya Stok / Beli Limited Item",
                                "value": "limited_item",
                                "description": "Cek Limited Item in-stock & harga jual",
                                "emoji": {"name": "👑"},
                                "default": True,
                            },
                            {
                                "label": "Tanya Top Up Robux / Eligibility",
                                "value": "robux_info",
                                "description": "Tanya rate, stok Robux, atau syarat Via Commun",
                                "emoji": {"name": "💎"},
                            },
                            {
                                "label": "Kendala Order / Lainnya",
                                "value": "other",
                                "description": "Bantuan kendala transaksi atau pertanyaan umum",
                                "emoji": {"name": "🛠️"},
                            },
                        ],
                    },
                },
                {
                    "type": 18,
                    "label": "Pertanyaan Kamu",
                    "component": {
                        "type": 4,
                        "custom_id": "question",
                        "style": 2,
                        "placeholder": "Contoh: Ada limited item apa aja yang in stock? atau mau tanya tentang order...",
                        "required": True,
                        "min_length": 2,
                        "max_length": 600,
                    },
                },
            ],
        },
    }
    try:
        await bot.http.request(route, json=modal_v2_payload)
    except Exception as e:
        log_debug("ticket.support_modal_fallback", error=str(e))
        fallback_payload = {
            "type": 9,
            "data": {
                "custom_id": MODAL_OPEN_SUPPORT_ID,
                "title": "Support & Tanya Limited Item",
                "components": [
                    {
                        "type": 1,
                        "components": [
                            {
                                "type": 4,
                                "custom_id": "question",
                                "label": "Pertanyaan (Limited Item / Kendala / Info)",
                                "style": 2,
                                "placeholder": "Tulis pertanyaan kamu di sini...",
                                "required": True,
                                "max_length": 600,
                            }
                        ],
                    }
                ],
            },
        }
        await bot.http.request(route, json=fallback_payload)


async def open_ticket_proof_modal(bot, interaction: discord.Interaction) -> bool:
    route = discord.http.Route(
        "POST",
        "/interactions/{interaction_id}/{interaction_token}/callback",
        interaction_id=interaction.id,
        interaction_token=interaction.token,
    )
    payload = {
        "type": 9,
        "data": {
            "custom_id": MODAL_TICKET_PROOF_ID,
            "title": "Upload Bukti Pembayaran",
            "components": [
                {
                    "type": 18,
                    "label": "Screenshot Bukti Pembayaran",
                    "description": "Pilih file gambar bukti transfer QRIS (.png/.jpg/.webp)",
                    "component": {
                        "type": 19,
                        "custom_id": "proof_image",
                        "min_values": 1,
                        "max_values": 1,
                        "required": True,
                    },
                }
            ],
        },
    }
    try:
        await bot.http.request(route, json=payload)
        return True
    except Exception as e:
        log_debug("ticket.proof_modal_fallback", error=str(e))
        return False


async def _handle_confirm_order_action(
    interaction: discord.Interaction,
    payment_method: Optional[str] = None,
) -> None:
    if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
        return
    store = get_ticket_store()
    ticket = await store.get_ticket(interaction.channel.id)
    if not ticket:
        await interaction.response.send_message("❌ Ticket tidak ditemukan.", ephemeral=True)
        return

    is_owner = str(interaction.user.id) == str(ticket.get("user_id"))
    if not (is_owner or is_staff_member(interaction.user, interaction.guild)):
        await interaction.response.send_message(
            "❌ Hanya pembuat ticket atau admin/support yang bisa konfirmasi order.",
            ephemeral=True,
        )
        return

    draft = await store.get_draft(interaction.channel.id) or {}
    if draft.get("method") == "group" and draft.get("eligibility_status") == "NOT_ELIGIBLE":
        await interaction.response.send_message(
            "⚠️ Akun belum eligible untuk Via Commun. Klik **✅ Lanjut Via Username (Send)** atau **✏️ Ubah Order** ya kak.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    res = await confirm_and_create_ticket_order(
        interaction.client,
        interaction.channel,
        interaction.guild,
        payment_method=payment_method,
    )
    if not res.get("ok"):
        await interaction.followup.send(f"❌ {res.get('message', 'Gagal membuat order.')}", ephemeral=True)
        return

    msg = f"✅ {res['message']}"
    if res.get("order_warning"):
        msg += f"\n⚠️ {res['order_warning']}"
    await interaction.followup.send(msg, ephemeral=True)


async def _handle_switch_to_send_and_confirm(interaction: discord.Interaction) -> None:
    """
    1-click handler when Via Commun is not eligible: switches draft method -> 'send' (Via Username),
    recalculates deterministically, and immediately creates the order + dynamic QRIS.
    """
    if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
        return
    store = get_ticket_store()
    ticket = await store.get_ticket(interaction.channel.id)
    if not ticket:
        await interaction.response.send_message("❌ Ticket tidak ditemukan.", ephemeral=True)
        return

    is_owner = str(interaction.user.id) == str(ticket.get("user_id"))
    if not (is_owner or is_staff_member(interaction.user, interaction.guild)):
        await interaction.response.send_message(
            "❌ Hanya pembuat ticket atau admin/support yang bisa konfirmasi order.",
            ephemeral=True,
        )
        return

    draft = await store.get_draft(interaction.channel.id) or {}
    if int(draft.get("is_locked") or 0) == 1:
        await interaction.response.send_message("⚠️ Order sudah dikunci pasca bukti bayar.", ephemeral=True)
        return
    if not draft.get("robux_amount"):
        await interaction.response.send_message("❌ Nominal Robux belum ada. Klik Ubah Order dulu ya.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    send_quote = compute_deterministic_quote(
        "send",
        int(draft["robux_amount"]),
        has_server_tag=bool(draft.get("has_server_tag")),
    )
    if not send_quote.get("ok"):
        await interaction.followup.send(f"❌ {send_quote.get('message')}", ephemeral=True)
        return

    new_rev = max(1, int(draft.get("revision_no") or 0) + 1)
    await cleanup_superseded_order_messages(
        interaction.channel,
        draft,
        new_rev,
        delete_qris=True,
        delete_choice=True,
        delete_revision=True,
        strip_welcome_summary=True,
    )

    await store.upsert_draft(
        interaction.channel.id,
        revision_no=new_rev,
        method="send",
        unit_rate=send_quote["unit_rate"],
        base_subtotal_idr=send_quote["base_subtotal_idr"],
        discount_percent=send_quote["discount_percent"],
        discount_idr=send_quote["discount_idr"],
        rate_note=send_quote["rate_note"],
        subtotal_idr=send_quote["subtotal_idr"],
        admin_fee_idr=send_quote["admin_fee_idr"],
        total_idr=send_quote["total_idr"],
        qris_message_id=None,
        payment_choice_message_id=None,
        revision_message_id=None,
        qris_status="NONE",
        payment_method=None,
        order_number=None,
        order_url=None,
    )

    res = await confirm_and_create_ticket_order(interaction.client, interaction.channel, interaction.guild)
    if not res.get("ok"):
        await interaction.followup.send(f"❌ {res.get('message', 'Gagal membuat order Via Send.')}", ephemeral=True)
        return

    msg = f"✅ Metode dialihkan ke **Via Send (Via Username)**! {res['message']}"
    if res.get("order_warning"):
        msg += f"\n⚠️ {res['order_warning']}"
    await interaction.followup.send(msg, ephemeral=True)


async def _handle_revise_order_button(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
        return
    store = get_ticket_store()
    ticket = await store.get_ticket(interaction.channel.id)
    if not ticket:
        await interaction.response.send_message("❌ Ticket tidak ditemukan.", ephemeral=True)
        return
    draft = await store.get_draft(interaction.channel.id) or {}
    if int(draft.get("is_locked") or 0) == 1:
        await interaction.response.send_message(
            "⚠️ Order udah dikunci karena bukti bayar udah masuk. Klik **Panggil Admin** kalau butuh bantuan ya kak.",
            ephemeral=True,
        )
        return

    await open_ticket_order_modal(
        bot=interaction.client,
        interaction=interaction,
        custom_id=MODAL_REVISE_TICKET_ID,
        title="Ubah Detail Order",
        defaults=draft,
    )


async def _handle_call_admin_action(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.channel, discord.TextChannel):
        return
    await interaction.response.defer(ephemeral=True)
    await escalate_ticket(
        bot=interaction.client,
        channel=interaction.channel,
        reason=f"Diminta oleh {interaction.user}",
        notify_customer=True,
    )
    await interaction.followup.send("✅ Admin/Support udah dipanggil ya kak!", ephemeral=True)


async def _handle_resume_ai_action(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
        return
    if not is_staff_member(interaction.user, interaction.guild):
        await interaction.response.send_message("❌ Hanya admin/support yang bisa mengaktifkan AI kembali.", ephemeral=True)
        return

    store = get_ticket_store()
    ticket = await store.get_ticket(interaction.channel.id)
    if not ticket:
        await interaction.response.send_message("❌ Ticket tidak ditemukan.", ephemeral=True)
        return
    draft = await store.get_draft(interaction.channel.id)
    if draft and int(draft.get("is_locked") or 0) == 1:
        await interaction.response.send_message(
            "⚠️ Draft udah dikunci pasca bukti pembayaran — AI tidak diaktifkan kembali demi keamanan.",
            ephemeral=True,
        )
        return

    await store.update_ticket(
        interaction.channel.id,
        ai_paused=0,
        paused_by=None,
        status="COLLECTING" if ticket.get("status") == "ESCALATED_ADMIN" else ticket.get("status"),
    )
    await interaction.response.send_message("🤖 AI CS diaktifkan kembali untuk membantu ticket ini.", ephemeral=False)


async def _handle_close_ticket_action(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
        return
    store = get_ticket_store()
    ticket = await store.get_ticket(interaction.channel.id)
    if not ticket:
        await interaction.response.send_message("❌ Channel ini bukan ticket aktif.", ephemeral=True)
        return

    if not is_staff_member(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "❌ Tombol **Tutup Ticket** hanya bisa digunakan oleh role Support / Admin.",
            ephemeral=True,
        )
        return

    await interaction.response.send_message("🔒 Menutup ticket...", ephemeral=True)
    await close_ticket_channel(
        bot=interaction.client,
        channel=interaction.channel,
        closed_by=interaction.user,
        reason=f"Ditutup via tombol oleh {interaction.user}",
    )


PAY_CHOOSE_QRIS_ID = "medusa:ticket:pay_choose_qris_id"
PAY_CHOOSE_QRIS_FOREIGN = "medusa:ticket:pay_choose_qris_foreign"
PAY_SELECT_BANK = "medusa:ticket:pay_select_bank"
PAY_SWITCH_QRIS_ID = "medusa:ticket:pay_switch_qris_id"
PAY_SWITCH_QRIS_FOREIGN = "medusa:ticket:pay_switch_qris_foreign"
PAY_SWITCH_BANK = "medusa:ticket:pay_switch_bank"
PAY_UPLOAD_PROOF = "medusa:ticket:pay_upload_proof"
PAY_REVISE_ORDER = "medusa:ticket:pay_revise_order"
PAY_CALL_ADMIN = "medusa:ticket:pay_call_admin"
COPY_BANK_PREFIX = "medusa:copy_bank:"
COPY_TICKET_NOMINAL = "medusa:ticket:copy_nominal"
COPY_TICKET_USERNAME = "medusa:ticket:copy_username"
COPY_TICKET_ORDER_ID = "medusa:ticket:copy_order_id"
COPY_TICKET_GAMEPASS_ID = "medusa:ticket:copy_gamepass_id"

_BANK_ACCOUNTS_BY_KEY = {
    acc["bank"].strip().lower(): acc["account_number"]
    for acc in BANK_TRANSFER_ACCOUNTS
}


def build_ticket_payment_choice_view(
    *,
    has_foreigner: bool = False,
    allow_bank: bool = False,
) -> discord.ui.View:
    """
    Dynamic persistent-by-custom_id selector allowing customer to pick:
    - QRIS Indonesia
    - QRIS Luar Negeri (if configured on guild)
    - Transfer Bank BCA/BRI/SeaBank (if subtotal >= Rp 1.000.000)
    """
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="QRIS Indonesia",
            emoji="🇮🇩",
            style=discord.ButtonStyle.primary,
            custom_id=PAY_CHOOSE_QRIS_ID,
            row=0,
        )
    )
    if has_foreigner:
        view.add_item(
            discord.ui.Button(
                label="QRIS Luar Negeri",
                emoji="🌐",
                style=discord.ButtonStyle.primary,
                custom_id=PAY_CHOOSE_QRIS_FOREIGN,
                row=0,
            )
        )
    if allow_bank:
        view.add_item(
            discord.ui.Button(
                label="Transfer Bank (BCA/BRI/SeaBank)",
                emoji="🏦",
                style=discord.ButtonStyle.success,
                custom_id=PAY_SELECT_BANK,
                row=0,
            )
        )
    view.add_item(
        discord.ui.Button(
            label="Ubah Nominal",
            emoji="✏️",
            style=discord.ButtonStyle.secondary,
            custom_id=PAY_REVISE_ORDER,
            row=1 if (has_foreigner and allow_bank) else 0,
        )
    )
    view.stop()
    return view


def build_ticket_qris_action_view(
    *,
    region: str = "indonesia",
    has_foreigner: bool = False,
    allow_bank: bool = False,
) -> discord.ui.View:
    """
    Action bar under Ticket QRIS embed with 1-click region toggle (Indonesia <-> Luar Negeri)
    and Bank Transfer switch (>= Rp 1.000.000). Handled persistently via handle_ticket_component_interaction.
    """
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="Upload Bukti Bayar",
            emoji="📸",
            style=discord.ButtonStyle.success,
            custom_id=PAY_UPLOAD_PROOF,
            row=0,
        )
    )
    if region == "luar_negeri":
        view.add_item(
            discord.ui.Button(
                label="Ganti ke QRIS Indonesia",
                emoji="🇮🇩",
                style=discord.ButtonStyle.primary,
                custom_id=PAY_SWITCH_QRIS_ID,
                row=0,
            )
        )
    elif has_foreigner:
        view.add_item(
            discord.ui.Button(
                label="Ganti ke QRIS Luar Negeri",
                emoji="🌐",
                style=discord.ButtonStyle.primary,
                custom_id=PAY_SWITCH_QRIS_FOREIGN,
                row=0,
            )
        )
    if allow_bank:
        view.add_item(
            discord.ui.Button(
                label="Ganti ke Transfer Bank",
                emoji="🏦",
                style=discord.ButtonStyle.primary,
                custom_id=PAY_SWITCH_BANK,
                row=0,
            )
        )
    view.add_item(
        discord.ui.Button(
            label="Ubah Nominal",
            emoji="✏️",
            style=discord.ButtonStyle.secondary,
            custom_id=PAY_REVISE_ORDER,
            row=1,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Panggil Admin",
            emoji="🙋",
            style=discord.ButtonStyle.secondary,
            custom_id=PAY_CALL_ADMIN,
            row=1,
        )
    )
    view.stop()
    return view


def build_ticket_bank_action_view(*, has_foreigner: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="Upload Bukti Bayar",
            emoji="📸",
            style=discord.ButtonStyle.success,
            custom_id=PAY_UPLOAD_PROOF,
            row=0,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Ganti ke QRIS Indonesia",
            emoji="🇮🇩",
            style=discord.ButtonStyle.primary,
            custom_id=PAY_SWITCH_QRIS_ID,
            row=0,
        )
    )
    if has_foreigner:
        view.add_item(
            discord.ui.Button(
                label="Ganti ke QRIS Luar Negeri",
                emoji="🌐",
                style=discord.ButtonStyle.primary,
                custom_id=PAY_SWITCH_QRIS_FOREIGN,
                row=0,
            )
        )
    view.add_item(
        discord.ui.Button(
            label="Copy BCA",
            emoji="📋",
            style=discord.ButtonStyle.secondary,
            custom_id=f"{COPY_BANK_PREFIX}bca",
            row=1,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Copy BRI",
            emoji="📋",
            style=discord.ButtonStyle.secondary,
            custom_id=f"{COPY_BANK_PREFIX}bri",
            row=1,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Copy SeaBank",
            emoji="📋",
            style=discord.ButtonStyle.secondary,
            custom_id=f"{COPY_BANK_PREFIX}seabank",
            row=1,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Copy Nominal",
            emoji="📋",
            style=discord.ButtonStyle.secondary,
            custom_id=COPY_TICKET_NOMINAL,
            row=1,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Ubah Nominal",
            emoji="✏️",
            style=discord.ButtonStyle.secondary,
            custom_id=PAY_REVISE_ORDER,
            row=2,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Panggil Admin",
            emoji="🙋",
            style=discord.ButtonStyle.secondary,
            custom_id=PAY_CALL_ADMIN,
            row=2,
        )
    )
    view.stop()
    return view


async def handle_ticket_component_interaction(
    bot,
    interaction: discord.Interaction,
    custom_id: str,
) -> bool:
    """
    Handles dynamic ticket component buttons (payment method/region selection & chat proof confirmation).
    Works persistently across bot restarts.
    """
    if custom_id.startswith(COPY_BANK_PREFIX):
        bank_key = custom_id[len(COPY_BANK_PREFIX) :].strip().lower()
        account_no = _BANK_ACCOUNTS_BY_KEY.get(bank_key)
        if not account_no:
            await interaction.response.send_message("❌ Nomor rekening tidak ditemukan.", ephemeral=True)
            return True
        # Plain raw digits only (no markdown/backticks) so Android/iOS long-press -> Copy Text copies exact digits
        await interaction.response.send_message(account_no, ephemeral=True)
        return True

    if custom_id in (COPY_TICKET_NOMINAL, COPY_TICKET_USERNAME, COPY_TICKET_ORDER_ID, COPY_TICKET_GAMEPASS_ID):
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("❌ Hanya tersedia di dalam channel ticket.", ephemeral=True)
            return True
        draft = await get_ticket_store().get_draft(interaction.channel.id) or {}
        if custom_id == COPY_TICKET_NOMINAL:
            pay_method = str(draft.get("payment_method") or "").lower()
            val = draft.get("subtotal_idr") if pay_method == "bank" else (draft.get("total_idr") or draft.get("subtotal_idr"))
            text = str(int(val)) if val else ""
            empty_msg = "❌ Nominal belum tersedia."
        elif custom_id == COPY_TICKET_USERNAME:
            text = str(draft.get("roblox_username") or "").strip()
            empty_msg = "❌ Username Roblox belum diisi."
        elif custom_id == COPY_TICKET_ORDER_ID:
            text = str(draft.get("order_number") or "").strip()
            empty_msg = "❌ Order Number belum terbuat."
        else:
            text = str(draft.get("gamepass_id") or "").strip()
            empty_msg = "ℹ️ Order ini tidak menggunakan Gamepass ID."
        await interaction.response.send_message(text if text else empty_msg, ephemeral=True)
        return True

    if custom_id in (PAY_CHOOSE_QRIS_ID, PAY_SWITCH_QRIS_ID):
        await _handle_confirm_order_action(interaction, payment_method="qris_id")
        return True
    if custom_id in (PAY_CHOOSE_QRIS_FOREIGN, PAY_SWITCH_QRIS_FOREIGN):
        await _handle_confirm_order_action(interaction, payment_method="qris_foreign")
        return True
    if custom_id in (PAY_SELECT_BANK, PAY_SWITCH_BANK):
        await _handle_confirm_order_action(interaction, payment_method="bank")
        return True
    if custom_id == PAY_UPLOAD_PROOF:
        opened = await open_ticket_proof_modal(bot, interaction)
        if not opened:
            await interaction.response.send_message(
                "📸 Langsung kirim screenshot bukti pembayaran di channel ticket ini ya kak!",
                ephemeral=True,
            )
        return True
    if custom_id == PAY_REVISE_ORDER:
        await _handle_revise_order_button(interaction)
        return True
    if custom_id == PAY_CALL_ADMIN:
        await _handle_call_admin_action(interaction)
        return True

    if custom_id.startswith(CHAT_PROOF_IGNORE_PREFIX):
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            return True
        store = get_ticket_store()
        ticket = await store.get_ticket(interaction.channel.id)
        if ticket:
            is_owner = str(interaction.user.id) == str(ticket.get("user_id"))
            if not (is_owner or is_staff_member(interaction.user, interaction.guild)):
                await interaction.response.send_message(
                    "❌ Hanya pembuat ticket atau admin/support yang bisa mengonfirmasi.",
                    ephemeral=True,
                )
                return True
        await interaction.response.defer(ephemeral=True)
        try:
            if interaction.message:
                await interaction.message.delete()
        except Exception:
            try:
                if interaction.message:
                    await interaction.message.edit(
                        content="👍 Oke kak, foto tersebut tidak dijadikan bukti pembayaran.",
                        view=None,
                    )
            except Exception:
                pass
        await interaction.followup.send("👍 Sip, foto tersebut tidak dijadikan bukti pembayaran.", ephemeral=True)
        return True

    if custom_id.startswith(CHAT_PROOF_CONFIRM_PREFIX):
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            return True
        msg_id_str = custom_id[len(CHAT_PROOF_CONFIRM_PREFIX) :].strip()
        store = get_ticket_store()
        ticket = await store.get_ticket(interaction.channel.id)
        if not ticket or ticket.get("status") == "CLOSED":
            await interaction.response.send_message("❌ Ticket sudah ditutup atau tidak ditemukan.", ephemeral=True)
            return True

        is_owner = str(interaction.user.id) == str(ticket.get("user_id"))
        if not (is_owner or is_staff_member(interaction.user, interaction.guild)):
            await interaction.response.send_message(
                "❌ Hanya pembuat ticket atau admin/support yang bisa mengonfirmasi bukti pembayaran.",
                ephemeral=True,
            )
            return True

        draft = await store.get_draft(interaction.channel.id) or {}
        if int(draft.get("is_locked") or 0) == 1:
            await interaction.response.send_message(
                "ℹ️ Bukti pembayaran untuk order ini sudah tersimpan sebelumnya.",
                ephemeral=True,
            )
            try:
                if interaction.message:
                    await interaction.message.edit(view=None)
            except Exception:
                pass
            return True

        if not msg_id_str.isdigit():
            await interaction.response.send_message("❌ Pesan gambar tidak valid.", ephemeral=True)
            return True

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            orig_msg = await interaction.channel.fetch_message(int(msg_id_str))
        except Exception:
            await interaction.followup.send(
                "❌ Pesan gambar tidak ditemukan (mungkin sudah dihapus). Gunakan tombol **📸 Upload Bukti Bayar** ya kak.",
                ephemeral=True,
            )
            return True

        image_url = get_message_image_url(orig_msg)
        if not image_url:
            await interaction.followup.send(
                "❌ Tidak ada lampiran gambar di pesan tersebut. Gunakan tombol **📸 Upload Bukti Bayar** ya kak.",
                ephemeral=True,
            )
            return True

        ok, feedback = await handle_proof_upload_from_url(
            bot,
            interaction.channel,
            orig_msg.author,
            ticket,
            image_url,
        )
        try:
            if interaction.message:
                await interaction.message.delete()
        except Exception:
            try:
                if interaction.message:
                    await interaction.message.edit(view=None)
            except Exception:
                pass

        prefix = "✅ " if ok else "⚠️ "
        await interaction.followup.send(f"{prefix}{feedback}", ephemeral=True)
        return True

    return False


async def handle_ticket_modal_submit(
    bot,
    interaction: discord.Interaction,
    custom_id: str,
    data: dict,
) -> bool:
    if custom_id == MODAL_OPEN_SUPPORT_ID:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("❌ Ticket hanya dapat dibuat di dalam server.", ephemeral=True)
            return True
        cfg = get_ticket_ai_config(interaction.guild.id)
        if not cfg.get("enabled"):
            await interaction.response.send_message(
                "⚠️ Sistem ticket sedang dinonaktifkan sementara oleh admin.",
                ephemeral=True,
            )
            return True

        values = extract_modal_values(data)
        topic = (values.get("topic") or "limited_item").strip()
        question = (values.get("question") or "").strip()

        await interaction.response.defer(ephemeral=True, thinking=True)
        channel, msg = await create_support_ticket_channel(
            bot=bot,
            guild=interaction.guild,
            member=interaction.user,
            topic=topic,
            question=question,
        )
        if not channel:
            await interaction.followup.send(f"❌ {msg}", ephemeral=True)
            return True
        await interaction.followup.send(f"✅ {msg}", ephemeral=True)
        return True

    if custom_id == MODAL_TICKET_PROOF_ID:
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            await interaction.response.send_message("❌ Gunakan tombol ini di dalam channel ticket.", ephemeral=True)
            return True
        att_data = extract_modal_attachment(data)
        if not att_data:
            await interaction.response.send_message("❌ File gambar bukti pembayaran tidak ditemukan.", ephemeral=True)
            return True
        content_type = (att_data.get("content_type") or "").lower()
        filename = (att_data.get("filename") or "").lower()
        image_url = att_data.get("url") or att_data.get("proxy_url")
        if not image_url or (
            not content_type.startswith("image/")
            and not filename.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))
        ):
            await interaction.response.send_message(
                "❌ File harus berupa gambar (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`).",
                ephemeral=True,
            )
            return True

        store = get_ticket_store()
        ticket = await store.get_ticket(interaction.channel.id)
        if not ticket:
            await interaction.response.send_message("❌ Ticket tidak ditemukan.", ephemeral=True)
            return True

        await interaction.response.defer(ephemeral=True)
        ok, feedback = await handle_proof_upload_from_url(bot, interaction.channel, interaction.user, ticket, image_url)
        prefix = "✅ " if ok else "⚠️ "
        await interaction.followup.send(f"{prefix}{feedback}", ephemeral=True)
        return True

    if custom_id not in (MODAL_OPEN_TICKET_ID, MODAL_REVISE_TICKET_ID):
        return False

    values = extract_modal_values(data)
    raw_username = (values.get("roblox_username") or "").strip()
    raw_amount = (values.get("amount") or "").strip()
    raw_currency = (values.get("currency") or "robux").strip()
    raw_method = (values.get("method") or "").strip()
    raw_gamepass = (values.get("gamepass_input") or "").strip()

    clean_username = sanitize_roblox_username(raw_username)
    norm_method = normalize_order_method(raw_method)
    parsed_gamepass_id = extract_gamepass_id(raw_gamepass) if raw_gamepass else None

    if not clean_username:
        await interaction.response.send_message(
            "❌ Username Roblox nggak valid nih kak. Contoh: `Sebas57chan`.",
            ephemeral=True,
        )
        return True
    if not norm_method:
        await interaction.response.send_message(
            "❌ Pilih salah satu metode ya: **Via Commun / Group Payout**, **Via Send**, atau **Gamepass**.",
            ephemeral=True,
        )
        return True
    if norm_method == "gamepass" and raw_gamepass and not parsed_gamepass_id:
        await interaction.response.send_message(
            "❌ Format Link / ID Gamepass tidak valid. Contoh: `https://www.roblox.com/game-pass/123456789` atau `123456789` (atau kosongkan dulu).",
            ephemeral=True,
        )
        return True

    if custom_id == MODAL_OPEN_TICKET_ID:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("❌ Ticket hanya dapat dibuat di dalam server.", ephemeral=True)
            return True

        cfg = get_ticket_ai_config(interaction.guild.id)
        if not cfg.get("enabled"):
            await interaction.response.send_message(
                "⚠️ Sistem ticket sedang dinonaktifkan sementara oleh admin.",
                ephemeral=True,
            )
            return True

        await interaction.response.defer(ephemeral=True, thinking=True)
        has_tag_open, _ = await check_member_has_server_tag(bot, interaction.guild, interaction.user, force_rest=True)
        quote = compute_quote_from_user_input(
            norm_method,
            raw_amount,
            raw_currency,
            has_server_tag=bool(has_tag_open),
        )
        if not quote.get("ok"):
            await interaction.followup.send(f"❌ {quote.get('message')}", ephemeral=True)
            return True

        parsed_robux = int(quote["robux_amount"])
        conversion_note = quote.get("conversion_note")
        channel, msg = await create_ticket_channel(
            bot=bot,
            guild=interaction.guild,
            member=interaction.user,
            initial_method=norm_method,
            initial_robux=parsed_robux,
            initial_username=clean_username,
            conversion_note=conversion_note,
            initial_gamepass_id=parsed_gamepass_id if norm_method == "gamepass" else None,
        )
        if not channel:
            await interaction.followup.send(f"❌ {msg}", ephemeral=True)
            return True
        await interaction.followup.send(f"✅ {msg}", ephemeral=True)
        return True

    # MODAL_REVISE_TICKET_ID — re-check eligibility + inline Confirm / Fallback buttons
    if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
        await interaction.response.send_message("❌ Gunakan di dalam channel ticket.", ephemeral=True)
        return True

    store = get_ticket_store()
    ticket = await store.get_ticket(interaction.channel.id)
    if not ticket or ticket.get("status") == "CLOSED":
        await interaction.response.send_message("❌ Channel ini bukan ticket aktif.", ephemeral=True)
        return True

    draft = await store.get_draft(interaction.channel.id) or {}
    if int(draft.get("is_locked") or 0) == 1:
        await interaction.response.send_message(
            "⚠️ Order udah dikunci karena bukti bayar udah masuk. Klik Panggil Admin untuk penyesuaian ya kak.",
            ephemeral=True,
        )
        return True

    await interaction.response.defer(ephemeral=True, thinking=True)
    owner_member = interaction.guild.get_member(int(ticket["user_id"]))
    has_tag_rev = bool(draft.get("has_server_tag"))
    if owner_member:
        checked_tag, _ = await check_member_has_server_tag(bot, interaction.guild, owner_member, force_rest=False)
        if checked_tag is not None:
            has_tag_rev = bool(checked_tag)

    quote = compute_quote_from_user_input(
        norm_method,
        raw_amount,
        raw_currency,
        has_server_tag=has_tag_rev,
    )
    if not quote.get("ok"):
        await interaction.followup.send(f"❌ {quote.get('message')}", ephemeral=True)
        return True

    parsed_robux = int(quote["robux_amount"])
    conversion_note = quote.get("conversion_note")
    elig = await check_username_commun_eligibility(getattr(bot, "http_session", None), clean_username)
    resolved_rblx = elig.get("username") or clean_username
    elig_status = ("ELIGIBLE" if elig.get("eligible") else "NOT_ELIGIBLE") if elig.get("checked") else "UNKNOWN"

    new_rev = int(draft.get("revision_no") or 0) + 1
    await cleanup_superseded_order_messages(
        interaction.channel,
        draft,
        new_rev,
        delete_qris=True,
        delete_choice=True,
        delete_revision=True,
        strip_welcome_summary=True,
    )

    updated_draft = await store.upsert_draft(
        interaction.channel.id,
        revision_no=new_rev,
        roblox_username=resolved_rblx,
        method=norm_method,
        robux_amount=parsed_robux,
        has_server_tag=1 if has_tag_rev else 0,
        gamepass_id=(parsed_gamepass_id or draft.get("gamepass_id")) if norm_method == "gamepass" else None,
        unit_rate=quote["unit_rate"],
        base_subtotal_idr=quote["base_subtotal_idr"],
        discount_percent=quote["discount_percent"],
        discount_idr=quote["discount_idr"],
        rate_note=quote["rate_note"],
        subtotal_idr=quote["subtotal_idr"],
        admin_fee_idr=quote["admin_fee_idr"],
        total_idr=quote["total_idr"],
        eligibility_status=elig_status,
        eligibility_note=elig.get("summary"),
        qris_message_id=None,
        payment_choice_message_id=None,
        revision_message_id=None,
        qris_status="NONE",
        payment_method=None,
        order_number=None,
        order_url=None,
    )
    updated_ticket = await store.update_ticket(interaction.channel.id, status="QUOTED") or ticket

    if norm_method == "group" and elig_status == "NOT_ELIGIBLE":
        send_quote = compute_deterministic_quote("send", parsed_robux, has_server_tag=has_tag_rev)
        fallback_embed = discord.Embed(
            title=f"⚠️ Revisi #{new_rev} — Akun Belum Eligible Via Commun",
            description=(
                f"{elig.get('summary')}\n\n"
                f"Saat ini akun `{resolved_rblx}` **hanya bisa top up Via Username (`Via Send`)** ya kak! ✈️"
            ),
            color=0xF59E0B,
        )
        if send_quote.get("ok"):
            fallback_embed.add_field(
                name="Estimasi Harga Via Username (Via Send)",
                value=format_price_breakdown_lines(
                    subtotal_idr=send_quote["subtotal_idr"],
                    admin_fee_idr=send_quote["admin_fee_idr"],
                    total_idr=send_quote["total_idr"],
                    base_subtotal_idr=send_quote.get("base_subtotal_idr"),
                    discount_percent=send_quote.get("discount_percent"),
                    discount_idr=send_quote.get("discount_idr"),
                    total_label="Total Bayar",
                    rate_note=send_quote.get("rate_note"),
                ),
                inline=False,
            )
        sent_rev = await interaction.channel.send(embed=fallback_embed, view=TicketEligibilityFallbackView())
        await store.upsert_draft(interaction.channel.id, revision_message_id=str(sent_rev.id))
        await interaction.followup.send("⚠️ Akun belum eligible Via Commun — cek konfirmasi Via Username di channel!", ephemeral=True)
        return True

    note_parts = []
    if elig_status == "ELIGIBLE":
        note_parts.append(f"✅ {elig.get('summary')}")
    if conversion_note:
        note_parts.append(f"💱 {conversion_note}")
    if quote.get("stock_warning"):
        note_parts.append(f"⚠️ {quote['stock_warning']}")
    if norm_method == "gamepass" and not updated_draft.get("gamepass_id"):
        gp_price = compute_gamepass_price_with_tax(parsed_robux)
        note_parts.append(
            f"🎮 Buat Gamepass seharga **{format_robux_amount(gp_price)} Robux** (terima bersih {format_robux_amount(parsed_robux)} Robux), "
            "lalu paste link/ID Gamepass di chat atau lewat **✏️ Ubah Order Lagi** sebelum Konfirmasi!"
        )
    else:
        note_parts.append(
            "Pesanan udah di-update! Langsung klik **✅ Konfirmasi & Buat Order** di bawah ini ya kak (nggak perlu scroll ke atas)."
        )

    embed = build_draft_summary_embed(
        updated_ticket,
        updated_draft,
        title=f"✏️ Revisi Pesanan — Rev #{new_rev}",
        color=0x3B82F6,
        extra_note="\n".join(note_parts),
    )
    sent_rev = await interaction.channel.send(embed=embed, view=TicketRevisionActionView())
    await store.upsert_draft(interaction.channel.id, revision_message_id=str(sent_rev.id))
    await interaction.followup.send("✅ Detail order udah diperbarui — langsung klik tombol Konfirmasi di bawah!", ephemeral=True)
    return True


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Order Robux",
        emoji="🎫",
        style=discord.ButtonStyle.primary,
        custom_id="medusa:ticket:open_panel",
    )
    async def open_ticket_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await open_ticket_order_modal(
            bot=interaction.client,
            interaction=interaction,
            custom_id=MODAL_OPEN_TICKET_ID,
            title="Order Robux — MedusaBlox",
        )

    @discord.ui.button(
        label="Support / Limited Item",
        emoji="💬",
        style=discord.ButtonStyle.success,
        custom_id="medusa:ticket:open_support_panel",
    )
    async def open_support_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await open_support_ticket_modal(interaction.client, interaction)

    @discord.ui.button(
        label="Cek Stok Live",
        emoji="📦",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:check_stock_panel",
    )
    async def check_stock_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        stock = load_stock_info()
        ok_lmt, lmt_items = await fetch_in_stock_limited_items(getattr(interaction.client, "http_session", None))

        desc = (
            f"• **Via Commun / Group Payout:** `{format_robux_amount(int(stock.get('group_payout', 0)))} Robux`\n"
            f"• **Via Send / Username:** `{format_robux_amount(int(stock.get('via_username', 0)))} Robux`\n"
            f"• **Gamepass:** `{format_robux_amount(int(stock.get('gamepass', 0)))} Robux`"
        )
        embed = discord.Embed(title="📦 Stok Live MedusaBlox", description=desc, color=0x2ECC71)
        if ok_lmt and lmt_items:
            preview_lines = []
            for it in lmt_items[:8]:
                price_str = format_rupiah(int(it["sell_price"])) if it.get("sell_price") else "Tanya Admin"
                preview_lines.append(f"• **{it.get('item_name')}** — `{price_str}`")
            if len(lmt_items) > 8:
                preview_lines.append(f"*...dan {len(lmt_items) - 8} item lainnya (buka Support Ticket untuk cek detail!)*")
            embed.add_field(
                name=f"👑 Limited Item In-Stock ({len(lmt_items)})",
                value="\n".join(preview_lines),
                inline=False,
            )
        else:
            embed.add_field(
                name="👑 Limited Item In-Stock",
                value="Buka tombol **💬 Support / Limited Item** untuk cek ketersediaan terbaru!",
                inline=False,
            )
        await interaction.followup.send(embed=embed, ephemeral=True)


class TicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Konfirmasi & Buat Order",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="medusa:ticket:confirm_order",
        row=0,
    )
    async def confirm_order_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_confirm_order_action(interaction)

    @discord.ui.button(
        label="Ubah Order",
        emoji="✏️",
        style=discord.ButtonStyle.primary,
        custom_id="medusa:ticket:revise_order",
        row=0,
    )
    async def revise_order_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_revise_order_button(interaction)

    @discord.ui.button(
        label="Upload Bukti",
        emoji="📸",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:upload_proof",
        row=0,
    )
    async def upload_proof_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        opened = await open_ticket_proof_modal(interaction.client, interaction)
        if not opened:
            await interaction.response.send_message(
                "📸 Langsung kirim screenshot bukti TF di channel ticket ini ya kak!",
                ephemeral=True,
            )

    @discord.ui.button(
        label="Panggil Admin",
        emoji="🙋",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:call_admin",
        row=1,
    )
    async def call_admin_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_call_admin_action(interaction)

    @discord.ui.button(
        label="Resume AI",
        emoji="🤖",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:resume_ai",
        row=1,
    )
    async def resume_ai_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_resume_ai_action(interaction)

    @discord.ui.button(
        label="Tutup Ticket",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="medusa:ticket:close_ticket",
        row=1,
    )
    async def close_ticket_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_close_ticket_action(interaction)


class TicketEligibilityFallbackView(discord.ui.View):
    """
    Shown when Via Commun eligibility check fails: lets customer confirm switching to
    Via Send (Via Username) in 1 click without scrolling.
    """

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Lanjut Via Username (Send)",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="medusa:ticket:switch_to_send_confirm",
        row=0,
    )
    async def switch_send_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_switch_to_send_and_confirm(interaction)

    @discord.ui.button(
        label="Ubah Order",
        emoji="✏️",
        style=discord.ButtonStyle.primary,
        custom_id="medusa:ticket:elig_revise_order",
        row=0,
    )
    async def elig_revise_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_revise_order_button(interaction)

    @discord.ui.button(
        label="Panggil Admin",
        emoji="🙋",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:elig_call_admin",
        row=1,
    )
    async def elig_call_admin_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_call_admin_action(interaction)

    @discord.ui.button(
        label="Tutup Ticket",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="medusa:ticket:elig_close_ticket",
        row=1,
    )
    async def elig_close_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_close_ticket_action(interaction)


class SupportTicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Panggil Admin",
        emoji="🙋",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:sup_call_admin",
    )
    async def sup_call_admin_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_call_admin_action(interaction)

    @discord.ui.button(
        label="Resume AI",
        emoji="🤖",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:sup_resume_ai",
    )
    async def sup_resume_ai_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_resume_ai_action(interaction)

    @discord.ui.button(
        label="Tutup Ticket",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="medusa:ticket:sup_close_ticket",
    )
    async def sup_close_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_close_ticket_action(interaction)


class TicketRevisionActionView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Konfirmasi & Buat Order",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="medusa:ticket:rev_confirm_order",
    )
    async def rev_confirm_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_confirm_order_action(interaction)

    @discord.ui.button(
        label="Ubah Order Lagi",
        emoji="✏️",
        style=discord.ButtonStyle.primary,
        custom_id="medusa:ticket:rev_edit_order",
    )
    async def rev_edit_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_revise_order_button(interaction)

    @discord.ui.button(
        label="Panggil Admin",
        emoji="🙋",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:rev_call_admin",
    )
    async def rev_call_admin_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_call_admin_action(interaction)


class TicketQrisActionView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Upload Bukti Bayar",
        emoji="📸",
        style=discord.ButtonStyle.success,
        custom_id="medusa:ticket:qris_upload_proof",
    )
    async def qris_upload_proof_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        opened = await open_ticket_proof_modal(interaction.client, interaction)
        if not opened:
            await interaction.response.send_message(
                "📸 Langsung kirim screenshot bukti TF di channel ticket ini ya kak!",
                ephemeral=True,
            )

    @discord.ui.button(
        label="Ubah Nominal",
        emoji="✏️",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:qris_revise_order",
    )
    async def qris_revise_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_revise_order_button(interaction)

    @discord.ui.button(
        label="Panggil Admin",
        emoji="🙋",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:qris_call_admin",
    )
    async def qris_call_admin_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_call_admin_action(interaction)


class TicketPaymentMethodChoiceView(discord.ui.View):
    """
    Displayed for orders > Rp 1.000.000 so customers can choose between
    Bank Transfer (BCA/BRI/SeaBank, 0 QRIS fee) or QRIS.
    """

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Transfer Bank (BCA/BRI/SeaBank)",
        emoji="🏦",
        style=discord.ButtonStyle.success,
        custom_id="medusa:ticket:pay_choose_bank",
    )
    async def choose_bank_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_confirm_order_action(interaction, payment_method="bank")

    @discord.ui.button(
        label="Bayar via QRIS",
        emoji="💳",
        style=discord.ButtonStyle.primary,
        custom_id="medusa:ticket:pay_choose_qris",
    )
    async def choose_qris_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_confirm_order_action(interaction, payment_method="qris")

    @discord.ui.button(
        label="Ubah Nominal",
        emoji="✏️",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:pay_choice_revise",
    )
    async def choice_revise_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_revise_order_button(interaction)


class TicketQrisWithBankActionView(discord.ui.View):
    """
    Attached to QRIS embeds when order subtotal > Rp 1.000.000 so customer can
    switch to Bank Transfer anytime before uploading proof.
    """

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Upload Bukti Bayar",
        emoji="📸",
        style=discord.ButtonStyle.success,
        custom_id="medusa:ticket:qris_bank_upload_proof",
    )
    async def qris_bank_upload_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        opened = await open_ticket_proof_modal(interaction.client, interaction)
        if not opened:
            await interaction.response.send_message(
                "📸 Langsung kirim screenshot bukti TF di channel ticket ini ya kak!",
                ephemeral=True,
            )

    @discord.ui.button(
        label="Ganti ke Transfer Bank",
        emoji="🏦",
        style=discord.ButtonStyle.primary,
        custom_id="medusa:ticket:qris_switch_bank",
    )
    async def qris_switch_bank_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_confirm_order_action(interaction, payment_method="bank")

    @discord.ui.button(
        label="Ubah Nominal",
        emoji="✏️",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:qris_bank_revise",
    )
    async def qris_bank_revise_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_revise_order_button(interaction)

    @discord.ui.button(
        label="Panggil Admin",
        emoji="🙋",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:qris_bank_call_admin",
    )
    async def qris_bank_call_admin_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_call_admin_action(interaction)


class TicketBankPaymentActionView(discord.ui.View):
    """
    Attached to Bank Transfer embeds (> Rp 1.000.000).
    """

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Upload Bukti Bayar",
        emoji="📸",
        style=discord.ButtonStyle.success,
        custom_id="medusa:ticket:bank_upload_proof",
    )
    async def bank_upload_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        opened = await open_ticket_proof_modal(interaction.client, interaction)
        if not opened:
            await interaction.response.send_message(
                "📸 Langsung kirim screenshot bukti transfer bank di channel ticket ini ya kak!",
                ephemeral=True,
            )

    @discord.ui.button(
        label="Ganti ke QRIS",
        emoji="💳",
        style=discord.ButtonStyle.primary,
        custom_id="medusa:ticket:bank_switch_qris",
    )
    async def bank_switch_qris_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_confirm_order_action(interaction, payment_method="qris")

    @discord.ui.button(
        label="Ubah Nominal",
        emoji="✏️",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:bank_revise_order",
    )
    async def bank_revise_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_revise_order_button(interaction)

    @discord.ui.button(
        label="Panggil Admin",
        emoji="🙋",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:bank_call_admin",
    )
    async def bank_call_admin_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_call_admin_action(interaction)


class TicketProofAdminView(discord.ui.View):
    """
    Attached to the payment-proof confirmation message.
    '✅ Selesai Pesanan' can ONLY be clicked by Admin / Support role.
    """

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Selesai Pesanan",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="medusa:ticket:complete_order",
    )
    async def complete_order_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            return
        if not is_staff_member(interaction.user, interaction.guild):
            await interaction.response.send_message(
                "❌ Tombol **Selesai Pesanan** hanya bisa diklik oleh role Admin/Support.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, feedback = await complete_ticket_order(interaction.client, interaction.channel, interaction.user)
        if ok:
            # Disable the button on the proof embed so it cannot be clicked twice
            try:
                if interaction.message:
                    await interaction.message.edit(view=None)
            except Exception:
                pass
        prefix = "✅ " if ok else "⚠️ "
        await interaction.followup.send(f"{prefix}{feedback}", ephemeral=True)

    @discord.ui.button(
        label="Tutup Ticket",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="medusa:ticket:proof_close_ticket",
        row=0,
    )
    async def proof_close_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await _handle_close_ticket_action(interaction)

    @discord.ui.button(
        label="Copy Username",
        emoji="📋",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:proof_copy_username",
        row=1,
    )
    async def proof_copy_username_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not isinstance(interaction.channel, discord.TextChannel):
            return
        draft = await get_ticket_store().get_draft(interaction.channel.id) or {}
        username = str(draft.get("roblox_username") or "").strip()
        await interaction.response.send_message(
            username if username else "❌ Username Roblox belum tersedia.",
            ephemeral=True,
        )

    @discord.ui.button(
        label="Copy Order ID",
        emoji="📋",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:proof_copy_order_id",
        row=1,
    )
    async def proof_copy_order_id_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not isinstance(interaction.channel, discord.TextChannel):
            return
        draft = await get_ticket_store().get_draft(interaction.channel.id) or {}
        order_no = str(draft.get("order_number") or "").strip()
        await interaction.response.send_message(
            order_no if order_no else "❌ Order Number belum tersedia.",
            ephemeral=True,
        )

    @discord.ui.button(
        label="Copy Gamepass ID",
        emoji="📋",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:proof_copy_gamepass_id",
        row=1,
    )
    async def proof_copy_gamepass_id_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not isinstance(interaction.channel, discord.TextChannel):
            return
        draft = await get_ticket_store().get_draft(interaction.channel.id) or {}
        gp_id = str(draft.get("gamepass_id") or "").strip()
        await interaction.response.send_message(
            gp_id if gp_id else "ℹ️ Order ini tidak menggunakan Gamepass ID.",
            ephemeral=True,
        )
