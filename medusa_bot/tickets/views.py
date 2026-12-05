from typing import Optional

import discord

from ..config import (
    CALC_RATES,
    CALC_TYPE_LABELS,
    get_calc_min_robux,
    get_calc_rates,
    get_ticket_ai_config,
)
from ..helpers import (
    extract_modal_attachment,
    extract_modal_values,
    log_debug,
    parse_robux_amount_input,
    sanitize_roblox_username,
)
from ..stock import format_robux_amount, load_stock_info
from .manager import (
    build_draft_summary_embed,
    close_ticket_channel,
    compute_deterministic_quote,
    confirm_and_create_ticket_order,
    create_ticket_channel,
    escalate_ticket,
    handle_proof_upload_from_url,
    is_staff_member,
    normalize_order_method,
    supersede_previous_qris_message,
)
from .store import get_ticket_store

MODAL_OPEN_TICKET_ID = "medusa_modal:open_ticket"
MODAL_REVISE_TICKET_ID = "medusa_modal:revise_ticket"
MODAL_ASK_AI_ID = "medusa_modal:ticket_ask_ai"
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
    """
    Opens a Discord Modal v2 dialog form with:
    - Username Roblox * (TextInput)
    - Amount * (TextInput, e.g. 1000rbx)
    - Method * (StringSelect dropdown with live rates from Control Plane)
    Falls back cleanly to classic ActionRow modal if Discord rejects Modal v2.
    """
    defaults = defaults or {}
    rates = get_calc_rates()
    g_rate = _format_rate_k(int(rates.get("group", CALC_RATES["group"])))
    s_rate = _format_rate_k(int(rates.get("send", CALC_RATES["send"])))
    gp_rate = _format_rate_k(int(rates.get("gamepass", CALC_RATES["gamepass"])))
    gig_rate = _format_rate_k(int(rates.get("gig", CALC_RATES["gig"])))

    default_username = str(defaults.get("roblox_username") or "").strip()
    default_amount = str(defaults.get("robux_amount") or "").strip()
    default_method = str(defaults.get("method") or "").strip().lower()

    method_options = [
        {
            "label": "Via Commun / Group Payout",
            "value": "group",
            "description": f"Rate {g_rate} / 1K Robux A/T",
            "emoji": {"name": "⚡"},
            **({"default": True} if default_method == "group" else {}),
        },
        {
            "label": "Via Send",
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
        {
            "label": "GIG (Gift In Game)",
            "value": "gig",
            "description": f"Rate {gig_rate} / 1K Robux A/T",
            "emoji": {"name": "🎁"},
            **({"default": True} if default_method == "gig" else {}),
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
        "placeholder": "1000rbx",
        "required": True,
        "min_length": 1,
        "max_length": 24,
    }
    if default_amount:
        amount_comp["value"] = default_amount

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
                    "type": 18,  # Label
                    "label": "Username Roblox",
                    "component": username_comp,
                },
                {
                    "type": 18,  # Label
                    "label": "Amount",
                    "component": amount_comp,
                },
                {
                    "type": 18,  # Label
                    "label": "Method",
                    "component": {
                        "type": 3,  # StringSelect
                        "custom_id": "method",
                        "placeholder": "Method (Group, Gamepass, Send)",
                        "min_values": 1,
                        "max_values": 1,
                        "required": True,
                        "options": method_options,
                    },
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
                                "label": "Amount (contoh: 1000rbx)",
                                "style": 1,
                                "placeholder": "1000rbx",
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
                                "label": "Method (Group / Gamepass / Send / GIG)",
                                "style": 1,
                                "placeholder": "Group / Gamepass / Send",
                                "required": True,
                                **({"value": default_method or "group"}),
                            }
                        ],
                    },
                ],
            },
        }
        await bot.http.request(route, json=fallback_payload)


async def open_ask_ai_modal(bot, interaction: discord.Interaction) -> None:
    route = discord.http.Route(
        "POST",
        "/interactions/{interaction_id}/{interaction_token}/callback",
        interaction_id=interaction.id,
        interaction_token=interaction.token,
    )
    payload = {
        "type": 9,
        "data": {
            "custom_id": MODAL_ASK_AI_ID,
            "title": "Tanya / Chat AI CS MedusaBlox",
            "components": [
                {
                    "type": 1,
                    "components": [
                        {
                            "type": 4,
                            "custom_id": "message",
                            "label": "Pesan / Pertanyaan / Revisi Order",
                            "style": 2,  # Paragraph
                            "placeholder": "Contoh: 'oke benar buatkan ordernya' atau 'ubah ke 1500 robux' atau 'stok gamepass aman?'",
                            "required": True,
                            "min_length": 1,
                            "max_length": 600,
                        }
                    ],
                }
            ],
        },
    }
    await bot.http.request(route, json=payload)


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
                    "type": 18,  # Label
                    "label": "Screenshot Bukti Pembayaran",
                    "description": "Pilih file gambar bukti transfer QRIS (.png/.jpg/.webp)",
                    "component": {
                        "type": 19,  # FileUpload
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


async def handle_ticket_modal_submit(
    bot,
    interaction: discord.Interaction,
    custom_id: str,
    data: dict,
) -> bool:
    """
    Processes all Ticket & AI modals (100% works WITHOUT Message Content Intent).
    Returns True if handled.
    """
    if custom_id == MODAL_ASK_AI_ID:
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            await interaction.response.send_message("❌ Gunakan tombol ini di dalam channel ticket.", ephemeral=True)
            return True
        values = extract_modal_values(data)
        user_text = (values.get("message") or "").strip()
        await interaction.response.defer(ephemeral=True)
        from ..ai.agent import handle_direct_modal_ai_chat

        ok, feedback = await handle_direct_modal_ai_chat(bot, interaction.channel, interaction.user, user_text)
        prefix = "✅ " if ok else "❌ "
        await interaction.followup.send(f"{prefix}{feedback}", ephemeral=True)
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
        await handle_proof_upload_from_url(bot, interaction.channel, interaction.user, ticket, image_url)
        await interaction.followup.send("✅ Bukti pembayaran berhasil dikirim ke admin!", ephemeral=True)
        return True

    if custom_id not in (MODAL_OPEN_TICKET_ID, MODAL_REVISE_TICKET_ID):
        return False

    values = extract_modal_values(data)
    raw_username = (values.get("roblox_username") or "").strip()
    raw_amount = (values.get("amount") or "").strip()
    raw_method = (values.get("method") or "").strip()

    clean_username = sanitize_roblox_username(raw_username)
    parsed_robux = parse_robux_amount_input(raw_amount)
    norm_method = normalize_order_method(raw_method)
    min_robux = get_calc_min_robux()

    if not clean_username:
        await interaction.response.send_message(
            "❌ Username Roblox tidak valid. Contoh: `Sebas57chan`.",
            ephemeral=True,
        )
        return True
    if not parsed_robux or parsed_robux < min_robux:
        await interaction.response.send_message(
            f"❌ Jumlah Robux tidak valid atau di bawah minimum (**{format_robux_amount(min_robux)} Robux**). Contoh: `1000rbx` atau `500`.",
            ephemeral=True,
        )
        return True
    if not norm_method:
        await interaction.response.send_message(
            "❌ Metode tidak dikenali. Pilih salah satu: **Group**, **Gamepass**, **Send**, atau **GIG**.",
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
                "⚠️ Sistem ticket pada server ini sedang dinonaktifkan oleh admin.",
                ephemeral=True,
            )
            return True

        await interaction.response.defer(ephemeral=True, thinking=True)
        channel, msg = await create_ticket_channel(
            bot=bot,
            guild=interaction.guild,
            member=interaction.user,
            initial_method=norm_method,
            initial_robux=parsed_robux,
            initial_username=clean_username,
        )
        if not channel:
            await interaction.followup.send(f"❌ {msg}", ephemeral=True)
            return True
        await interaction.followup.send(f"✅ {msg}", ephemeral=True)
        return True

    # MODAL_REVISE_TICKET_ID — deterministic revision inside an existing ticket (0 AI tokens)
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
            "⚠️ Order sudah dikunci karena bukti pembayaran sudah masuk. Hubungi admin untuk penyesuaian.",
            ephemeral=True,
        )
        return True

    quote = compute_deterministic_quote(norm_method, parsed_robux)
    if not quote.get("ok"):
        await interaction.response.send_message(f"❌ {quote.get('message')}", ephemeral=True)
        return True

    await interaction.response.defer(ephemeral=True)
    new_rev = int(draft.get("revision_no") or 0) + 1
    if draft.get("qris_status") == "ACTIVE":
        await supersede_previous_qris_message(interaction.channel, draft, new_rev)

    updated_draft = await store.upsert_draft(
        interaction.channel.id,
        revision_no=new_rev,
        roblox_username=clean_username,
        method=norm_method,
        robux_amount=parsed_robux,
        unit_rate=quote["unit_rate"],
        subtotal_idr=quote["subtotal_idr"],
        admin_fee_idr=quote["admin_fee_idr"],
        total_idr=quote["total_idr"],
        qris_status="SUPERSEDED" if draft.get("qris_status") == "ACTIVE" else "NONE",
        order_number=None,
        order_url=None,
    )
    updated_ticket = await store.update_ticket(interaction.channel.id, status="QUOTED") or ticket

    note = (
        (f"⚠️ {quote['stock_warning']}\n\n" if quote.get("stock_warning") else "")
        + "Detail pesanan berhasil diperbarui. Klik **✅ Konfirmasi & Buat Order** (atau balas `benar`) untuk menerbitkan order & QRIS baru."
    )
    embed = build_draft_summary_embed(
        updated_ticket,
        updated_draft,
        title=f"✏️ Revisi Pesanan — Rev #{new_rev}",
        color=0x3B82F6,
        extra_note=note,
    )
    await interaction.channel.send(embed=embed)
    await interaction.followup.send("✅ Draft pesanan berhasil direvisi.", ephemeral=True)
    return True


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Buka Ticket Order",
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
        label="Cek Stok Live",
        emoji="📦",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:check_stock_panel",
    )
    async def check_stock_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        stock = load_stock_info()
        embed = discord.Embed(
            title="📦 Stok Robux MedusaBlox",
            description=(
                f"• **Gamepass:** `{format_robux_amount(int(stock.get('gamepass', 0)))} Robux`\n"
                f"• **Instant Group (Payout):** `{format_robux_amount(int(stock.get('group_payout', 0)))} Robux`\n"
                f"• **Via Username / Send:** `{format_robux_amount(int(stock.get('via_username', 0)))} Robux`"
            ),
            color=0x2ECC71,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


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
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            return
        store = get_ticket_store()
        ticket = await store.get_ticket(interaction.channel.id)
        if not ticket:
            await interaction.response.send_message("❌ Ticket tidak ditemukan.", ephemeral=True)
            return

        is_owner = str(interaction.user.id) == str(ticket.get("user_id"))
        if not (is_owner or is_staff_member(interaction.user, interaction.guild)):
            await interaction.response.send_message("❌ Hanya pembuat ticket atau admin yang bisa konfirmasi order.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        res = await confirm_and_create_ticket_order(interaction.client, interaction.channel, interaction.guild)
        if not res.get("ok"):
            await interaction.followup.send(f"❌ {res.get('message', 'Gagal membuat order.')}", ephemeral=True)
            return

        msg = f"✅ {res['message']}"
        if res.get("order_warning"):
            msg += f"\n⚠️ {res['order_warning']}"
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(
        label="Ubah Order",
        emoji="✏️",
        style=discord.ButtonStyle.primary,
        custom_id="medusa:ticket:revise_order",
        row=0,
    )
    async def revise_order_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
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
                "⚠️ Order sudah dikunci pasca bukti pembayaran. Klik Panggil Admin untuk bantuan.",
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

    @discord.ui.button(
        label="Tanya / Chat AI",
        emoji="💬",
        style=discord.ButtonStyle.primary,
        custom_id="medusa:ticket:ask_ai",
        row=0,
    )
    async def ask_ai_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await open_ask_ai_modal(interaction.client, interaction)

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
            bot_mention = interaction.client.user.mention if interaction.client.user else "@MedusaBot"
            await interaction.response.send_message(
                f"📸 Silakan **Reply** pesan QRIS / tag {bot_mention} sambil melampirkan screenshot bukti bayar ya kak.",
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
        if not isinstance(interaction.channel, discord.TextChannel):
            return
        await interaction.response.defer(ephemeral=True)
        await escalate_ticket(
            bot=interaction.client,
            channel=interaction.channel,
            reason=f"Diminta langsung oleh {interaction.user}",
            notify_customer=True,
        )
        await interaction.followup.send("✅ Admin sudah dipanggil dan AI dijeda di ticket ini.", ephemeral=True)

    @discord.ui.button(
        label="Resume AI",
        emoji="🤖",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:resume_ai",
        row=1,
    )
    async def resume_ai_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            return
        if not is_staff_member(interaction.user, interaction.guild):
            await interaction.response.send_message("❌ Hanya admin/staff yang bisa mengaktifkan AI kembali.", ephemeral=True)
            return

        store = get_ticket_store()
        ticket = await store.get_ticket(interaction.channel.id)
        if not ticket:
            await interaction.response.send_message("❌ Ticket tidak ditemukan di database lokal.", ephemeral=True)
            return
        draft = await store.get_draft(interaction.channel.id)
        if draft and draft.get("is_locked"):
            await interaction.response.send_message(
                "⚠️ Draft order sudah dikunci pasca bukti pembayaran — AI tidak diaktifkan kembali demi keamanan.",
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

    @discord.ui.button(
        label="Tutup Ticket",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="medusa:ticket:close_ticket",
        row=1,
    )
    async def close_ticket_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            return
        store = get_ticket_store()
        ticket = await store.get_ticket(interaction.channel.id)
        if not ticket:
            await interaction.response.send_message("❌ Channel ini bukan ticket aktif.", ephemeral=True)
            return

        is_owner = str(interaction.user.id) == str(ticket.get("user_id"))
        if not (is_owner or is_staff_member(interaction.user, interaction.guild)):
            await interaction.response.send_message("❌ Kamu tidak punya izin menutup ticket ini.", ephemeral=True)
            return

        await interaction.response.send_message("🔒 Menutup ticket...", ephemeral=True)
        await close_ticket_channel(
            bot=interaction.client,
            channel=interaction.channel,
            closed_by=interaction.user,
            reason=f"Ditutup via tombol oleh {interaction.user}",
        )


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
            bot_mention = interaction.client.user.mention if interaction.client.user else "@MedusaBot"
            await interaction.response.send_message(
                f"📸 Silakan **Reply** pesan QRIS ini / tag {bot_mention} sambil melampirkan screenshot bukti bayar ya kak.",
                ephemeral=True,
            )

    @discord.ui.button(
        label="Ubah Nominal",
        emoji="✏️",
        style=discord.ButtonStyle.secondary,
        custom_id="medusa:ticket:qris_revise_order",
    )
    async def qris_revise_btn(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            return
        store = get_ticket_store()
        draft = await store.get_draft(interaction.channel.id) or {}
        if int(draft.get("is_locked") or 0) == 1:
            await interaction.response.send_message(
                "⚠️ Order sudah dikunci pasca bukti pembayaran.",
                ephemeral=True,
            )
            return
        await open_ticket_order_modal(
            bot=interaction.client,
            interaction=interaction,
            custom_id=MODAL_REVISE_TICKET_ID,
            title="Ubah Nominal / Detail Order",
            defaults=draft,
        )
