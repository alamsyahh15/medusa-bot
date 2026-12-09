import asyncio
import math
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord import app_commands

from .config import (
    CALC_MIN_ROBUX,
    MEDUSABLOX_DISCORD_INVITE_URL,
    MEDUSABLOX_GUILD_ID,
    ROBLOX_API_KEY,
    add_merchant_product,
    delete_guild_config,
    delete_leaderboard_config,
    delete_merchant_product,
    delete_rating_log_config,
    delete_sticky_config,
    get_all_product_names,
    get_autodelete_config,
    get_guild_config,
    get_leaderboard_config,
    get_merchant,
    get_merchant_codes,
    get_merchant_product_names,
    get_order_role_ids,
    get_rating_log_config,
    get_server_tag_config,
    get_server_tag_discount_config,
    get_sticky_config,
    get_ticket_ai_config,
    has_qris_config,
    load_merchant_config,
    save_dm_order_session,
    set_autodelete_config,
    set_guild_config,
    set_leaderboard_config,
    set_merchant_config,
    set_order_role_config,
    set_rating_log_config,
    set_sticky_config,
    set_ticket_ai_config,
)
from .helpers import (
    DM_ORDER_QRIS_SELECT_ID,
    DM_ORDER_UPLOAD_BUTTON_ID,
    MODAL_CALCULATE_ID,
    MODAL_DM_PAYMENT_PREFIX,
    MODAL_ELIGIBLE_ID,
    STICKY_CALCULATE_BUTTON_ID,
    STICKY_ELIGIBLE_BUTTON_ID,
    apply_admin_fee,
    build_calc_result_embed,
    build_calc_usage_embed,
    build_dm_order_embed,
    build_dm_order_view,
    build_dynamic_qris_payload,
    build_halloween_profile_embed,
    build_leaderboard_embed,
    build_roblox_group_share_url,
    calculate_qris_admin_fee,
    calculate_qris_total_with_admin_fee,
    delete_sticky_message_by_id,
    ensure_order_interaction_access,
    extract_dm_order_metadata_from_message,
    extract_modal_attachment,
    extract_modal_values,
    extract_ticket_identity,
    fetch_and_render_leaderboard,
    fetch_leaderboard_data,
    fetch_user_commission,
    find_member_in_guild,
    format_bank_transfer_accounts_block,
    format_datetime_gmt7,
    format_discount_percent,
    format_remaining_time,
    format_roblox_join_date,
    format_rupiah,
    generate_qris_image,
    get_autodelete_whitelist_roles,
    get_configured_roblox_group_ids,
    get_configured_roblox_groups,
    get_configured_reseller_groups,
    get_dm_order_session,
    get_group_membership,
    get_message_image_url,
    get_order_roles,
    get_pending_dm_payment_upload,
    get_roblox_group_names,
    get_roblox_user_avatar_url,
    is_bank_transfer_eligible,
    log_debug,
    lookup_roblox_user,
    make_dynamic_qris,
    open_calculate_modal,
    open_dm_payment_modal,
    open_eligible_modal,
    parse_calc_amount_with_currency,
    parse_calc_value,
    parse_merchant_name_from_qris_payload,
    parse_robux_amount_input,
    place_external_order,
    place_marketplace_order,
    process_dm_order_payment_upload,
    refresh_channel_stickies,
    resolve_text_channel,
    sanitize_roblox_username,
    send_interaction_message,
    send_sticky_message,
    set_pending_dm_payment_upload,
    sync_autodelete_automod_rule,
    upload_marketplace_payment_proof,
    upload_payment_proof,
    validate_qris,
)
from .rating import ManualRatingSetupView, RatingAdminProductView, RatingRequestView
from .server_tag import (
    check_member_has_server_tag,
    resolve_server_tag_role,
    sync_guild_server_tag_roles,
    sync_member_server_tag_role,
)
from .tickets.store import get_ticket_store
from .tickets.views import (
    TicketPanelView,
    handle_ticket_component_interaction,
    handle_ticket_modal_submit,
)


class PaymentContextModal(discord.ui.Modal, title="Upload Payment"):
    def __init__(self, bot, message: discord.Message):
        super().__init__()
        self.bot = bot
        self.message = message
        self.order_number = discord.ui.TextInput(
            label="Order Number",
            placeholder="Contoh: EXT-ABCDEFGH",
            required=True,
            max_length=64,
        )
        self.add_item(self.order_number)

    async def on_submit(self, interaction: discord.Interaction):
        if not await ensure_order_interaction_access(interaction):
            return

        order_number = (self.order_number.value or "").strip()
        if not order_number:
            await interaction.response.send_message("❌ Order number wajib diisi.", ephemeral=True)
            return

        image_url = get_message_image_url(self.message)
        if not image_url:
            await interaction.response.send_message(
                "❌ Message yang dipilih tidak punya gambar bukti pembayaran.",
                ephemeral=True,
            )
            return

        log_debug(
            "payment.context_submit",
            author=getattr(interaction.user, "id", None),
            guild=getattr(interaction.guild, "id", None),
            order_number=order_number,
            message_id=getattr(self.message, "id", None),
        )
        await interaction.response.defer(thinking=True)
        try:
            upload_response = await upload_payment_proof(self.bot.http_session, order_number, image_url)
        except Exception as e:
            await interaction.followup.send(f"❌ Gagal upload payment proof: {e}")
            return

        if not upload_response or not upload_response.get("success"):
            error_message = upload_response["message"] if upload_response and upload_response.get("message") else "Gagal upload payment proof."
            await interaction.followup.send(f"❌ {error_message}")
            return

        upload_data = upload_response.get("data") or {}
        embed = discord.Embed(
            title="✅ Payment berhasil diupload",
            description=upload_response.get("message", "Payment uploaded successfully."),
            color=0x2ECC71,
        )
        embed.add_field(name="Order Number", value=upload_data.get("order_number", order_number), inline=True)
        embed.add_field(name="Status", value=upload_data.get("status", "done"), inline=True)
        embed.add_field(name="Image URL", value=f"[Klik untuk buka bukti bayar]({image_url})", inline=False)
        await interaction.followup.send(embed=embed)


class PaymentMerchantContextModal(discord.ui.Modal, title="Upload Payment Merchant"):
    def __init__(self, bot, message: discord.Message):
        super().__init__()
        self.bot = bot
        self.message = message
        self.order_number = discord.ui.TextInput(
            label="Order Number",
            placeholder="Contoh: MPO-MELONZ-FMJ1WN",
            required=True,
            max_length=64,
        )
        self.add_item(self.order_number)

    async def on_submit(self, interaction: discord.Interaction):
        order_number = (self.order_number.value or "").strip()
        if not order_number:
            await interaction.response.send_message("❌ Order number wajib diisi.", ephemeral=True)
            return

        image_url = get_message_image_url(self.message)
        if not image_url:
            await interaction.response.send_message(
                "❌ Message yang dipilih tidak punya gambar bukti pembayaran.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        try:
            upload_response = await upload_marketplace_payment_proof(self.bot.http_session, order_number, image_url)
        except Exception as e:
            await interaction.followup.send(f"❌ Gagal upload payment proof: {e}")
            return

        if not upload_response or not upload_response.get("success"):
            error_message = upload_response["message"] if upload_response and upload_response.get("message") else "Gagal upload payment proof."
            await interaction.followup.send(f"❌ {error_message}")
            return

        upload_data = upload_response.get("data") or {}
        embed = discord.Embed(
            title="✅ Payment Merchant Berhasil Diupload",
            description=upload_response.get("message", "Payment uploaded successfully."),
            color=0x2ECC71,
        )
        embed.add_field(name="Order Number", value=upload_data.get("order_number", order_number), inline=True)
        embed.add_field(name="Status", value=upload_data.get("status", "done"), inline=True)
        embed.add_field(name="Image URL", value=f"[Klik untuk buka bukti bayar]({image_url})", inline=False)
        await interaction.followup.send(embed=embed)


class SendKeyModal(discord.ui.Modal, title="Form Send Key"):
    def __init__(self, bot, target_user: discord.User, product_name: str, merchant_name: str):
        super().__init__()
        self.bot = bot
        self.target_user = target_user
        self.product_name = product_name
        self.merchant_name = merchant_name

        display_product = product_name if product_name else merchant_name
        self.key_input = discord.ui.TextInput(
            label="License Key",
            placeholder="Masukkan license key",
            required=True,
            max_length=256,
        )
        self.how_to_input = discord.ui.TextInput(
            label="How to Use (Opsional)",
            placeholder=f"Default: Copy key di atas, terus masukin ke {display_product} script loader.",
            required=False,
            style=discord.TextStyle.paragraph,
            max_length=1000,
        )
        self.add_item(self.key_input)
        self.add_item(self.how_to_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        key_val = (self.key_input.value or "").strip()
        how_to_val = (self.how_to_input.value or "").strip()

        if not key_val:
            await interaction.followup.send("❌ License key wajib diisi.", ephemeral=True)
            return

        display_merchant = self.merchant_name if self.merchant_name else self.product_name
        display_product = self.product_name if self.product_name else self.merchant_name

        if display_merchant and display_product and display_merchant != display_product:
            desc_text = f"Kamu dapet key baru dari **{display_merchant}**,\ntipe **{display_product}**:"
        else:
            desc_text = f"Kamu dapet key baru dari **{display_product}**:"

        how_to_clean = (
            how_to_val
            if how_to_val
            else f"Copy key di atas, terus masukin ke {display_merchant} script loader."
        )

        embed = discord.Embed(
            title="🔑 Key Baru Untuk Kamu!",
            description=desc_text,
            color=0x8A2BE2,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="🔑 Your Key",
            value=f"```\n{key_val}\n```",
            inline=False,
        )
        embed.add_field(
            name="⌛ Valid For",
            value=display_product,
            inline=False,
        )
        embed.add_field(
            name="📖 How to Use",
            value=how_to_clean,
            inline=False,
        )
        embed.add_field(
            name="⚠️ Important",
            value="Jangan share key ini ke siapapun!",
            inline=False,
        )
        embed.set_footer(text=f"{display_merchant} • Key System")

        try:
            await self.target_user.send(embed=embed)
        except discord.Forbidden:
            await interaction.followup.send(
                f"❌ Gagal mengirim DM ke {self.target_user.mention} (`{self.target_user.name}`). User mematikan pesan DM dari anggota server.",
                ephemeral=True,
            )
            return
        except Exception as e:
            await interaction.followup.send(
                f"❌ Gagal mengirim DM ke {self.target_user.mention}: {e}",
                ephemeral=True,
            )
            return

        confirm_embed = discord.Embed(
            title="✅ Key Berhasil Dikirim!",
            description=f"Key telah berhasil dikirimkan via Direct Message (DM) ke {self.target_user.mention} (`{self.target_user.name}`).",
            color=0x2ECC71,
        )
        confirm_embed.add_field(name="Target User", value=f"{self.target_user.mention} (`{self.target_user.id}`)", inline=True)
        confirm_embed.add_field(name="Product", value=display_product, inline=True)
        confirm_embed.add_field(name="Key", value=f"`{key_val}`", inline=False)
        if how_to_val:
            confirm_embed.add_field(name="How to Use (Custom)", value=how_to_val, inline=False)

        await interaction.followup.send(embed=confirm_embed, ephemeral=True)


class SendKeyUserSelectView(discord.ui.View):
    def __init__(self, bot, product_name: str, merchant_name: str):
        super().__init__(timeout=180)
        self.bot = bot
        self.product_name = product_name
        self.merchant_name = merchant_name

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="Pilih user target untuk menerima key...",
        min_values=1,
        max_values=1,
    )
    async def select_user(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        target_user = select.values[0]
        await interaction.response.send_modal(
            SendKeyModal(self.bot, target_user, self.product_name, self.merchant_name)
        )


class MarketplaceOrderModal(discord.ui.Modal, title="Form Order Merchant"):
    def __init__(self, bot, merchant_code: str, product_name: str, total_price: int):
        super().__init__()
        self.bot = bot
        self.merchant_code = merchant_code
        self.product_name = product_name
        self.total_price = total_price

        self.customer_name = discord.ui.TextInput(
            label="Customer Name",
            placeholder="Masukkan nama customer",
            required=True,
            max_length=64,
        )
        self.add_item(self.customer_name)

    async def on_submit(self, interaction: discord.Interaction):
        cust_name = (self.customer_name.value or "").strip()
        if not cust_name:
            await interaction.response.send_message("❌ Customer name wajib diisi.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        try:
            res = await place_marketplace_order(
                self.bot.http_session,
                merchant_code=self.merchant_code,
                customer_name=cust_name,
                product_name=self.product_name,
                total_price=self.total_price,
            )
        except Exception as e:
            await interaction.followup.send(f"❌ Gagal mengirim order: {e}")
            return

        if not res or not res.get("success"):
            err_msg = res.get("message", "Gagal memproses order marketplace.") if res else "Gagal memproses order."
            await interaction.followup.send(f"❌ {err_msg}")
            return

        order_data = res.get("data") or {}
        order_num = order_data.get("order_number") or order_data.get("order_id") or res.get("order_number") or "-"

        original_amount = self.total_price
        fee_amount = calculate_qris_admin_fee(original_amount)
        final_amount = calculate_qris_total_with_admin_fee(original_amount)

        embed = discord.Embed(
            title="🛍️ Marketplace Order Berhasil!",
            description=res.get("message", "Order marketplace berhasil dibuat."),
            color=0x2ECC71,
        )
        embed.add_field(name="Order Number", value=f"`{order_num}`", inline=False)
        embed.add_field(name="Merchant Code", value=self.merchant_code, inline=True)
        embed.add_field(name="Customer Name", value=cust_name, inline=True)
        embed.add_field(name="Product Name", value=self.product_name, inline=True)
        embed.add_field(name="Subtotal", value=format_rupiah(original_amount), inline=True)
        embed.add_field(name="Biaya Admin (0.7%)", value=format_rupiah(fee_amount), inline=True)
        embed.add_field(name="Total Bayar", value=format_rupiah(final_amount), inline=True)

        file = None
        guild_config = get_guild_config(interaction.guild.id) if interaction.guild else None
        if guild_config and guild_config.get("static_qris"):
            merchant_name = (
                guild_config.get("merchant_name")
                or parse_merchant_name_from_qris_payload(guild_config.get("static_qris", ""))
                or "Merchant"
            )
            try:
                payload = build_dynamic_qris_payload(guild_config["static_qris"], original_amount)
                if not payload:
                    raise ValueError("Format payload QRIS tidak valid.")
                image_bytes = generate_qris_image(
                    payload,
                    final_amount,
                    merchant_name,
                    original_amount=original_amount,
                )
                filename = f"qris_{final_amount}.png"
                file = discord.File(image_bytes, filename=filename)
                embed.set_image(url=f"attachment://{filename}")
            except Exception as e:
                log_debug("marketplace_qris_gen_error", error=str(e))

        embed.set_footer(text="Gunakan /paymentmerchant atau Apps > Upload Payment Merchant untuk mengunggah bukti bayar.")

        if file:
            await interaction.followup.send(file=file, embed=embed)
        else:
            await interaction.followup.send(embed=embed)


class EmptyProductSelect(discord.ui.Select):
    def __init__(self):
        options = [discord.SelectOption(label="Tidak ada produk tersedia", value="none")]
        super().__init__(placeholder="Tidak ada produk pada merchant ini", disabled=True, options=options)


class ProductSelect(discord.ui.Select):
    def __init__(self, products: list):
        options = []
        for prod in products[:25]:
            p_name = prod.get("product_name", "")
            p_price = prod.get("price", 0)
            options.append(
                discord.SelectOption(
                    label=p_name[:100],
                    value=p_name,
                    description=format_rupiah(p_price),
                )
            )
        super().__init__(
            placeholder="Pilih Produk...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        selected_prod = self.values[0]
        self.view.selected_product_name = selected_prod
        for opt in self.options:
            opt.default = (opt.value == selected_prod)
        for prod in self.view.products:
            if prod.get("product_name") == selected_prod:
                self.view.selected_product_price = prod.get("price", 0)
                break
        self.view.update_order_button_state()
        await interaction.response.edit_message(view=self.view)


class MerchantSelect(discord.ui.Select):
    def __init__(self, merchants: dict):
        options = []
        for code, data in list(merchants.items())[:25]:
            m_name = data.get("merchant_name", code)
            options.append(
                discord.SelectOption(
                    label=f"{m_name} ({code})"[:100],
                    value=code,
                    description=f"Code: {code}",
                )
            )
        super().__init__(
            placeholder="Pilih Merchant...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        merchant_code = self.values[0]
        self.view.selected_merchant_code = merchant_code
        for opt in self.options:
            opt.default = (opt.value == merchant_code)

        merchant_data = get_merchant(merchant_code) or {}
        products = merchant_data.get("products", [])
        self.view.products = products
        self.view.selected_product_name = None
        self.view.selected_product_price = None

        self.view.remove_product_select()
        if products:
            self.view.add_product_select(products)
        else:
            self.view.add_empty_product_select()

        self.view.update_order_button_state()
        await interaction.response.edit_message(view=self.view)


class OrderButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Lanjutkan Order", style=discord.ButtonStyle.primary, disabled=True)

    async def callback(self, interaction: discord.Interaction):
        if not self.view.selected_merchant_code or not self.view.selected_product_name:
            await interaction.response.send_message("❌ Mohon pilih merchant dan produk terlebih dahulu.", ephemeral=True)
            return

        modal = MarketplaceOrderModal(
            bot=self.view.bot,
            merchant_code=self.view.selected_merchant_code,
            product_name=self.view.selected_product_name,
            total_price=self.view.selected_product_price or 0,
        )
        await interaction.response.send_modal(modal)


class MarketplaceOrderView(discord.ui.View):
    def __init__(self, bot, merchants: dict):
        super().__init__(timeout=180)
        self.bot = bot
        self.merchants = merchants
        self.selected_merchant_code = None
        self.selected_product_name = None
        self.selected_product_price = None
        self.products = []

        self.merchant_select = MerchantSelect(merchants)
        self.add_item(self.merchant_select)
        self.order_button = OrderButton()
        self.add_item(self.order_button)

    def remove_product_select(self):
        items_to_remove = [item for item in self.children if isinstance(item, (ProductSelect, EmptyProductSelect))]
        for item in items_to_remove:
            self.remove_item(item)

    def add_product_select(self, products):
        prod_select = ProductSelect(products)
        self.remove_item(self.order_button)
        self.add_item(prod_select)
        self.add_item(self.order_button)

    def add_empty_product_select(self):
        empty_select = EmptyProductSelect()
        self.remove_item(self.order_button)
        self.add_item(empty_select)
        self.add_item(self.order_button)

class CheckPaginationView(discord.ui.View):
    def __init__(
        self,
        author_id: int,
        title_text: str,
        author_text: str,
        author_url: Optional[str],
        avatar_url: Optional[str],
        items: list,
        eligible_count: int,
        page_size: int = 15
    ):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.title_text = title_text
        self.author_text = author_text
        self.author_url = author_url
        self.avatar_url = avatar_url
        self.items = items
        self.eligible_count = eligible_count
        self.total_count = len(items)
        self.page_size = page_size
        self.current_page = 0
        self.total_pages = math.ceil(self.total_count / page_size) if self.total_count > 0 else 1
        self.update_buttons()

    def update_buttons(self):
        self.prev_button.disabled = (self.current_page <= 0)
        self.next_button.disabled = (self.current_page >= self.total_pages - 1)

    def build_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=self.title_text,
            color=0x2B2D31
        )
        if self.author_url:
            embed.set_author(name=self.author_text, url=self.author_url)
        else:
            embed.set_author(name=self.author_text)
        if self.avatar_url:
            embed.set_thumbnail(url=self.avatar_url)

        start_idx = self.current_page * self.page_size
        end_idx = start_idx + self.page_size
        page_items = self.items[start_idx:end_idx]

        lines = [item["formatted_line"] for item in page_items]
        embed.description = ("\n\n" + "\n".join(lines)) if lines else "Tidak ada group."

        embed.set_footer(text=f"{self.eligible_count}/{self.total_count} eligible • page {self.current_page + 1} of {self.total_pages}")
        return embed

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary, custom_id="check_prev")
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ Tombol ini hanya bisa digunakan oleh pemanggil command.", ephemeral=True)
            return
        if self.current_page > 0:
            self.current_page -= 1
            self.update_buttons()
            await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, custom_id="check_next")
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ Tombol ini hanya bisa digunakan oleh pemanggil command.", ephemeral=True)
            return
        if self.current_page < self.total_pages - 1:
            self.current_page += 1
            self.update_buttons()
            await interaction.response.edit_message(embed=self.build_embed(), view=self)


from .stock import register_stock_commands


class QRISRegionSelect(discord.ui.Select):
    def __init__(self, has_foreigner: bool = True):
        options = [
            discord.SelectOption(
                label="Indonesia",
                value="indonesia",
                emoji="🇮🇩",
                description="QRIS Domestik (BCA, ShopeePay, Dana, GoPay, OVO, dll.)",
            ),
            discord.SelectOption(
                label="Luar Negeri",
                value="luar_negeri",
                emoji="🌐",
                description="QRIS Luar Negeri (Cross-Border)" if has_foreigner else "Belum disetup di server ini",
            ),
        ]
        super().__init__(
            placeholder="Pilih region pembayaran QRIS...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await self.view.handle_region_selection(interaction, self.values[0])


class QRISRegionSelectView(discord.ui.View):
    def __init__(self, author_id: int, amount: int, guild_id: int, has_foreigner: bool = True):
        super().__init__(timeout=120)
        self.author_id = author_id
        self.amount = amount
        self.guild_id = guild_id
        self.message: Optional[discord.Message] = None
        self.select_menu = QRISRegionSelect(has_foreigner=has_foreigner)
        self.add_item(self.select_menu)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Hanya yang menjalankan command yang bisa memilih region pembayaran.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self):
        try:
            for item in self.children:
                item.disabled = True
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass

    async def handle_region_selection(self, interaction: discord.Interaction, selected_region: str):
        guild_config = get_guild_config(self.guild_id)
        if not guild_config or not guild_config.get("static_qris"):
            await interaction.response.send_message("❌ Konfigurasi QRIS server tidak ditemukan.", ephemeral=True)
            return

        if selected_region == "luar_negeri":
            target_payload = guild_config.get("foreigner_static_qris")
            if not target_payload:
                await interaction.response.send_message(
                    "❌ QRIS Luar Negeri (Foreigner) belum dikonfigurasi di server ini. Admin dapat menyetelnya via `/qrissetup`.",
                    ephemeral=True,
                )
                return
            region_name = "Luar Negeri"
        else:
            target_payload = guild_config.get("static_qris")
            region_name = "Indonesia"

        merchant_name = (
            guild_config.get("merchant_name")
            or parse_merchant_name_from_qris_payload(target_payload)
            or "Merchant"
        )

        original_amount = self.amount
        fee_amount = calculate_qris_admin_fee(original_amount)
        final_amount = calculate_qris_total_with_admin_fee(original_amount)

        await interaction.response.defer()
        try:
            payload = build_dynamic_qris_payload(target_payload, original_amount)
            if not payload:
                raise ValueError("Format payload QRIS tidak valid atau gagal diproses.")
            image_bytes = generate_qris_image(
                payload,
                final_amount,
                merchant_name,
                original_amount=original_amount,
            )
        except Exception as e:
            await interaction.followup.send(f"❌ Gagal generate QR: {e}", ephemeral=True)
            return

        desc = (
            f"Metode: **{region_name}**\n"
            f"Subtotal: **{format_rupiah(original_amount)}**\n"
            f"Biaya admin (0.7%): **{format_rupiah(fee_amount)}**\n"
            f"Total bayar: **{format_rupiah(final_amount)}**"
        )
        file = discord.File(image_bytes, filename=f"qris_{final_amount}.png")
        embed = discord.Embed(title=f"💳 QRIS Payment ({region_name})", description=desc, color=0x1A1F5E)
        embed.set_image(url=f"attachment://qris_{final_amount}.png")
        embed.set_footer(text=f"E-Wallet transaction cannot be refunded • {merchant_name}")

        self.stop()
        await interaction.edit_original_response(embed=embed, attachments=[file], view=None)


class HalloweenProfileRefreshView(discord.ui.View):
    def __init__(self, target_member: discord.Member, author_id: int):
        super().__init__(timeout=180)
        self.target_member = target_member
        self.author_id = author_id
        self.message: Optional[discord.Message] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Hanya orang yang menjalankan perintah ini yang dapat menekan tombol Refresh.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self):
        try:
            for item in self.children:
                item.disabled = True
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary)
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild:
            await interaction.response.send_message("❌ Hanya dapat digunakan di server.", ephemeral=True)
            return

        bot_member = interaction.guild.me or interaction.guild.get_member(interaction.client.user.id)
        if not bot_member or not bot_member.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "❌ Bot memerlukan izin **Manage Server** (`Kelola Server`) untuk membaca data undangan.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        try:
            invites = await interaction.guild.invites()
        except discord.Forbidden:
            await interaction.followup.send(
                "❌ Bot tidak memiliki izin Manage Server untuk membaca data undangan.",
                ephemeral=True,
            )
            return
        except Exception as e:
            await interaction.followup.send(f"❌ Gagal memperbarui data: {e}", ephemeral=True)
            return

        target_invites = [inv for inv in invites if inv.inviter and inv.inviter.id == self.target_member.id]
        total_invites = sum(inv.uses or 0 for inv in target_invites)

        inviter_totals: dict[int, int] = {}
        for inv in invites:
            if inv.inviter:
                inviter_totals[inv.inviter.id] = inviter_totals.get(inv.inviter.id, 0) + (inv.uses or 0)

        active_inviters = {uid: count for uid, count in inviter_totals.items() if count > 0}
        sorted_inviters = sorted(active_inviters.items(), key=lambda item: item[1], reverse=True)

        rank = None
        for idx, (inviter_id, _) in enumerate(sorted_inviters, start=1):
            if inviter_id == self.target_member.id:
                rank = idx
                break

        embed = build_halloween_profile_embed(
            guild=interaction.guild,
            member=self.target_member,
            total_invites=total_invites,
            active_invites=target_invites,
            rank=rank,
            total_inviters=len(sorted_inviters),
        )

        await interaction.edit_original_response(embed=embed, view=self)


def register_slash_commands(bot):
    register_stock_commands(bot)

    @bot.tree.command(name="qris", description="Generate QRIS dinamis")
    @app_commands.describe(amount="Nominal IDR, contoh 26000")
    async def qris_generate(interaction: discord.Interaction, amount: int):
        guild_config = get_guild_config(interaction.guild.id)
        static_qris = guild_config.get("static_qris") if guild_config else None
        if not guild_config or not static_qris:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="⚙️ QRIS belum dikonfigurasi",
                    description="Admin perlu setup dulu dengan `/qrissetup`",
                    color=0xE67E22,
                ),
                ephemeral=True,
            )
            return

        if amount <= 0:
            await interaction.response.send_message("❌ Nominal harus lebih dari 0.", ephemeral=True)
            return
        if amount > 50_000_000:
            await interaction.response.send_message("❌ Melebihi batas maksimum Rp 50.000.000.", ephemeral=True)
            return

        fee_amount = calculate_qris_admin_fee(amount)
        final_amount = calculate_qris_total_with_admin_fee(amount)

        embed = discord.Embed(
            title="💳 Pilih Region Pembayaran QRIS",
            description=(
                f"Subtotal: **{format_rupiah(amount)}**\n"
                f"Biaya admin (0.7%): **{format_rupiah(fee_amount)}**\n"
                f"Total bayar: **{format_rupiah(final_amount)}**\n\n"
                "Silakan pilih metode/region pembayaran pada dropdown di bawah:"
            ),
            color=0x1A1F5E,
        )
        embed.set_footer(text="Pilih region untuk memunculkan kode QRIS")

        has_foreigner = bool(guild_config.get("foreigner_static_qris"))
        view = QRISRegionSelectView(
            author_id=interaction.user.id,
            amount=amount,
            guild_id=interaction.guild.id,
            has_foreigner=has_foreigner,
        )
        await interaction.response.send_message(embed=embed, view=view)
        try:
            view.message = await interaction.original_response()
        except Exception:
            pass

    @bot.tree.command(name="calc", description="Kalkulasi Robux dan IDR")
    @app_commands.describe(value="Contoh: 500, 15k, atau 100rb")
    async def calc_slash(interaction: discord.Interaction, value: Optional[str] = None):
        if not value:
            await interaction.response.send_message(embed=build_calc_usage_embed(), ephemeral=True)
            return

        parsed = parse_calc_value(value)
        if not parsed:
            await interaction.response.send_message(
                "❌ Format tidak valid. Contoh: `/calc value:500`, `/calc value:15k`, atau `/calc value:100rb`",
                ephemeral=True,
            )
            return

        calc_mode, amount = parsed
        if amount <= 0:
            await interaction.response.send_message("❌ Nilai harus lebih dari 0.", ephemeral=True)
            return
        if calc_mode == "robux" and amount < CALC_MIN_ROBUX:
            await interaction.response.send_message(
                f"❌ Minimum kalkulasi adalah **{CALC_MIN_ROBUX} Robux**.",
                ephemeral=True,
            )
            return
        has_tag_calc = False
        if interaction.guild and isinstance(interaction.user, discord.Member):
            checked_tag, _ = await check_member_has_server_tag(bot, interaction.guild, interaction.user, force_rest=False)
            has_tag_calc = bool(checked_tag)
        await interaction.response.send_message(
            embed=build_calc_result_embed(calc_mode, amount, has_server_tag=has_tag_calc)
        )
        if interaction.guild and interaction.channel:
            await refresh_channel_stickies(bot, interaction.guild.id, interaction.channel.id, force=True)

    @bot.tree.command(name="qrissetup", description="Setup QRIS untuk server ini (Admin only)")
    @app_commands.describe(
        static_payload="Payload QRIS statis lokal / Indonesia",
        foreigner_static_payload="Payload QRIS statis luar negeri / foreigner (opsional)",
        merchant_name="Nama merchant yang tampil di QR (opsional, otomatis dideteksi dari payload)",
    )
    @app_commands.default_permissions(administrator=True)
    async def qris_setup(
        interaction: discord.Interaction,
        static_payload: str,
        foreigner_static_payload: Optional[str] = None,
        merchant_name: Optional[str] = None,
    ):
        await interaction.response.defer(ephemeral=True)
        static_payload = (static_payload or "").replace("\r", "").replace("\n", "").strip()
        if not validate_qris(static_payload):
            await interaction.followup.send(
                embed=discord.Embed(
                    title="❌ Payload Indonesia tidak valid",
                    description="Pastikan payload dimulai `000201`, mengandung `5802ID`, dan merupakan QRIS statis (`010211`).",
                    color=0xE74C3C,
                ),
                ephemeral=True,
            )
            return

        clean_foreigner = None
        if foreigner_static_payload:
            clean_foreigner = foreigner_static_payload.replace("\r", "").replace("\n", "").strip()
            if not validate_qris(clean_foreigner):
                await interaction.followup.send(
                    embed=discord.Embed(
                        title="❌ Payload Luar Negeri tidak valid",
                        description="Pastikan payload dimulai `000201`, mengandung `5802ID`, dan merupakan QRIS statis (`010211`).",
                        color=0xE74C3C,
                    ),
                    ephemeral=True,
                )
                return

        detected_name = parse_merchant_name_from_qris_payload(static_payload)
        if not detected_name and clean_foreigner:
            detected_name = parse_merchant_name_from_qris_payload(clean_foreigner)

        effective_merchant = (merchant_name or "").strip() or detected_name or "Merchant"
        set_guild_config(interaction.guild.id, static_payload, effective_merchant, clean_foreigner)
        fee_status = "✅ Aktif untuk semua nominal (+0.7%)"
        embed = discord.Embed(title="✅ QRIS berhasil dikonfigurasi!", color=0x2ECC71)
        embed.add_field(name="Merchant", value=effective_merchant, inline=False)
        embed.add_field(name="Payload Indonesia", value=f"`{static_payload[:50]}...`", inline=False)
        if clean_foreigner:
            embed.add_field(name="Payload Luar Negeri", value=f"`{clean_foreigner[:50]}...`", inline=False)
        embed.add_field(name="Biaya Admin", value=fee_status, inline=False)
        embed.add_field(name="Test sekarang", value="`/qris amount:10000` atau `/qris amount:10000 region:Luar Negeri`", inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(name="qrisinfo", description="Lihat konfigurasi QRIS server ini")
    async def qris_info(interaction: discord.Interaction):
        cfg = get_guild_config(interaction.guild.id)
        if not cfg or not cfg.get("static_qris") or not cfg.get("merchant_name"):
            await interaction.response.send_message(embed=discord.Embed(title="⚙️ Belum ada konfigurasi QRIS", description="Admin gunakan `/qrissetup`.", color=0xE67E22), ephemeral=True)
            return
        fee_status = "✅ Aktif untuk semua nominal (+0.7%)"
        allowed_roles = get_order_roles(interaction.guild)
        allowed_role_text = ", ".join(role.mention for role in allowed_roles) if allowed_roles else "Semua member"
        embed = discord.Embed(title="📋 Konfigurasi QRIS Server", color=0x1A1F5E)
        embed.add_field(name="Merchant", value=cfg["merchant_name"], inline=False)
        embed.add_field(name="Payload Indonesia", value=f"`{cfg['static_qris'][:50]}...`", inline=False)
        foreigner_preview = f"`{cfg['foreigner_static_qris'][:50]}...`" if cfg.get("foreigner_static_qris") else "Belum diatur"
        embed.add_field(name="Payload Luar Negeri", value=foreigner_preview, inline=False)
        embed.add_field(name="Biaya Admin", value=fee_status, inline=False)
        embed.add_field(name="Role Order/Payment", value=allowed_role_text, inline=False)
        embed.add_field(name="Status", value="✅ Aktif", inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name="qrisreset", description="Hapus konfigurasi QRIS server ini (Admin only)")
    @app_commands.default_permissions(administrator=True)
    async def qris_reset(interaction: discord.Interaction):
        if not has_qris_config(interaction.guild.id):
            await interaction.response.send_message("⚠️ Server ini belum memiliki konfigurasi QRIS.", ephemeral=True)
            return
        delete_guild_config(interaction.guild.id)
        await interaction.response.send_message(embed=discord.Embed(title="🗑️ Konfigurasi QRIS dihapus", description="Gunakan `/qrissetup` untuk mengatur ulang.", color=0xE74C3C), ephemeral=True)

    @bot.tree.command(name="qrishelp", description="Tampilkan semua perintah QRIS Bot")
    async def qris_help(interaction: discord.Interaction):
        embed = discord.Embed(title="📖 QRIS Bot — Bantuan", color=0x1A1F5E)
        embed.add_field(name="/qris", value="Generate QRIS dinamis. Contoh: `/qris amount:26000` atau `/qris amount:26000 region:Luar Negeri`", inline=False)
        embed.add_field(name="/calc", value="Kalkulasi Robux/IDR untuk semua metode sekaligus. Contoh: `/calc value:500`, `/calc value:15k`, atau `/calc value:100rb`", inline=False)
        embed.add_field(name="/check", value="Cek apakah user Roblox sudah 3 hari di group. Contoh: `/check username_roblox`", inline=False)
        embed.add_field(name="/check-reseller", value="Cek apakah user Roblox sudah eligible di group reseller. Contoh: `/check-reseller username_roblox`", inline=False)
        embed.add_field(name="/commision", value="Cek rincian komisi user Roblox. Contoh: `/commision username_roblox`", inline=False)
        embed.add_field(name="Apps > Giveaway Check", value="Klik kanan message pendaftaran lalu jalankan context menu ini untuk cek giveaway.", inline=False)
        embed.add_field(name="/order", value="Buat order manual via slash. Contoh: `/order username amount`", inline=False)
        embed.add_field(name="/dm-order", value="Buat order manual lalu kirim pilihan QRIS & tombol upload bukti bayar ke DM member. Contoh: `/dm-order username amount member`", inline=False)
        embed.add_field(name="Apps > Upload Payment", value="Klik kanan message bukti bayar lalu isi `order_number` di popup modal.", inline=False)
        embed.add_field(name="/ratingsetup 🔒", value="Set atau hapus channel log review/rating.", inline=False)
        embed.add_field(name="/rating 🔒", value="Kirim pesan rating yang punya dropdown untuk ulasan bintang 1-5.", inline=False)
        embed.add_field(name="/manual-rating 🔒", value="Input dan kirim testimoni/rating secara manual oleh Admin.", inline=False)
        embed.add_field(name="/leaderboard", value="Tampilkan leaderboard Top 10 Spender.", inline=False)
        embed.add_field(name="/profile 🎃", value="Cek profil Halloween dan total perolehan Pumpkin dari invite server kamu.", inline=False)
        embed.add_field(name="/setrole 🔒", value="Kelola beberapa role untuk akses `/order`, `/payment`, dan `Apps > Upload Payment` dengan action `add`, `remove`, atau `clear`.", inline=False)
        embed.add_field(name="/setup-autodelete 🔒", value="Aktifkan/matikan auto-delete pesan yang mengandung URL & `discord.gg` serta atur role whitelist (`ignore_role`). (Admin only)", inline=False)
        embed.add_field(name="/setup-egilible 🔒", value="Pasang/matikan sticky message & tombol pop-up Cek Eligibilitas (`/check`). (Admin only)", inline=False)
        embed.add_field(name="/setup-calculate 🔒", value="Pasang/matikan sticky message & tombol pop-up Kalkulator Robux/IDR (`/calc`). (Admin only)", inline=False)
        embed.add_field(name="/qrissetup 🔒", value="Setup QRIS server ini (Payload Indonesia & Luar Negeri). (Admin only)", inline=False)
        embed.add_field(name="/qrisinfo", value="Lihat konfigurasi QRIS.", inline=False)
        embed.add_field(name="/qrisreset 🔒", value="Hapus konfigurasi QRIS. (Admin only)", inline=False)
        embed.add_field(name="/leaderboardset 🔒", value="Set atau remove channel leaderboard. (Admin only)", inline=False)
        embed.add_field(name="/leaderboard-update 🔒", value="Update leaderboard sekarang. (Admin only)", inline=False)
        embed.add_field(name="Privacy Policy", value="[Klik di sini](https://alamsyahh15.github.io/medusa-bot/privacy.html)", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _handle_check_groups(interaction: discord.Interaction, username_roblox: str, config_type: str = "community"):
        username_roblox = sanitize_roblox_username(username_roblox) or username_roblox.strip()
        log_debug("check.slash_invoked", config_type=config_type, author=getattr(interaction.user, "id", None), guild=getattr(interaction.guild, "id", None), username=username_roblox)
        if not username_roblox:
            await interaction.response.send_message("❌ Username Roblox wajib diisi.", ephemeral=True)
            return

        if config_type == "reseller":
            group_configs = get_configured_reseller_groups()
            config_err_msg = "❌ File `reseller_groups.json` atau `RESELLER_GROUP_IDS` belum diset di environment bot."
        else:
            group_configs = get_configured_roblox_groups()
            config_err_msg = "❌ `ROBLOX_GROUP_IDS` atau `community_groups.json` belum diset di environment bot."

        if not group_configs or not ROBLOX_API_KEY:
            await interaction.response.send_message(config_err_msg, ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        try:
            user_data = await lookup_roblox_user(bot.http_session, username_roblox)
            if not user_data:
                await interaction.followup.send(f"❌ Username Roblox `{username_roblox}` tidak ditemukan atau terkena filter banned user.")
                return

            if config_type == "reseller":
                group_ids = [g["group_id"] for g in group_configs]
                group_names = await get_roblox_group_names(bot.http_session, group_ids)
                avatar_url = await get_roblox_user_avatar_url(bot.http_session, user_data["id"])

                now_utc = datetime.now(timezone.utc)
                semaphore = asyncio.Semaphore(10)

                async def process_group_reseller(config):
                    group_id = config["group_id"]
                    min_days = config["min_days"]
                    group_name = (config.get("name") or group_names.get(group_id, f"Group {group_id}")).strip()
                    group_url = build_roblox_group_share_url(group_id)

                    async with semaphore:
                        try:
                            membership = await get_group_membership(bot.http_session, group_id, user_data["id"])
                        except Exception:
                            return {
                                "group_id": group_id,
                                "is_ready": False,
                                "formatted_line": f"❕ **[{group_name}]({group_url})** (this group hides its member list from every configured key)"
                            }

                    if not membership:
                        return {
                            "group_id": group_id,
                            "is_ready": False,
                            "formatted_line": f"❌ **[{group_name}]({group_url})** (join first)"
                        }

                    create_time_raw = membership.get("createTime")
                    if not create_time_raw:
                        return {
                            "group_id": group_id,
                            "is_ready": False,
                            "formatted_line": f"❕ **[{group_name}]({group_url})** (data createTime tidak ditemukan)"
                        }

                    create_time = datetime.fromisoformat(create_time_raw.replace("Z", "+00:00"))
                    available_at = create_time + timedelta(days=min_days)
                    is_ready = now_utc >= available_at

                    if is_ready:
                        line = f"✅ **[{group_name}]({group_url})** (joined {format_roblox_join_date(create_time)})"
                    else:
                        rem_str = format_remaining_time(available_at, now_utc)
                        line = f"❕ **[{group_name}]({group_url})** ({rem_str})"

                    return {
                        "group_id": group_id,
                        "is_ready": is_ready,
                        "formatted_line": line
                    }

                group_items = list(await asyncio.gather(*(process_group_reseller(cfg) for cfg in group_configs)))
                eligible_count = sum(1 for item in group_items if item["is_ready"])

                if interaction.guild:
                    store_title = f"{interaction.guild.name} reseller groups"
                else:
                    store_title = "Roblox reseller groups"

                author_text = f"{user_data.get('displayName', user_data['name'])} (@{user_data['name']})"
                author_url = f"https://www.roblox.com/users/{user_data['id']}/profile"

                view = CheckPaginationView(
                    author_id=interaction.user.id,
                    title_text=store_title,
                    author_text=author_text,
                    author_url=author_url,
                    avatar_url=avatar_url,
                    items=group_items,
                    eligible_count=eligible_count,
                    page_size=15
                )
                initial_embed = view.build_embed()
                await send_interaction_message(interaction, embed=initial_embed, view=view)

            else:
                now_utc = datetime.now(timezone.utc)
                semaphore = asyncio.Semaphore(10)

                async def process_group(index, config):
                    group_id = config["group_id"]
                    min_days = config["min_days"]
                    async with semaphore:
                        try:
                            membership = await get_group_membership(bot.http_session, group_id, user_data["id"])
                        except Exception:
                            membership = None
                    return index, config, membership

                results = await asyncio.gather(*(process_group(idx, cfg) for idx, cfg in enumerate(group_configs, start=1)))

                group_lines = []
                has_ready_group = False
                earliest_available_at = None
                missing_group_ids = []

                for index, config, membership in results:
                    group_id = config["group_id"]
                    min_days = config["min_days"]

                    if not membership or not membership.get("createTime"):
                        missing_group_ids.append((index, group_id))
                        group_lines.append(
                            f"**Group {index}** (`{group_id}`)\nBelum join group ini."
                        )
                        continue

                    create_time_raw = membership.get("createTime")
                    create_time = datetime.fromisoformat(create_time_raw.replace("Z", "+00:00"))
                    available_at = create_time + timedelta(days=min_days)

                    is_ready = now_utc >= available_at

                    if is_ready:
                        has_ready_group = True
                        group_lines.append(
                            f"**Group {index}** (`{group_id}`)\nSudah join sejak {format_datetime_gmt7(create_time)}.\nStatus: siap dipakai untuk order."
                        )
                    else:
                        if earliest_available_at is None or available_at < earliest_available_at:
                            earliest_available_at = available_at
                        group_lines.append(
                            f"**Group {index}** (`{group_id}`)\nSudah join sejak {format_datetime_gmt7(create_time)}.\nBisa dipakai untuk order mulai {format_datetime_gmt7(available_at)}."
                        )

                embed = discord.Embed(
                    title="🔍 Hasil Cek Membership Roblox",
                    description="User bisa order instant group jika minimal ada satu group yang sudah diikuti selama 3 hari.",
                    color=0x2ECC71 if has_ready_group else 0xF1C40F,
                )
                embed.add_field(name="Username", value=user_data["name"], inline=True)
                embed.add_field(name="Display Name", value=user_data.get("displayName") or user_data["name"], inline=True)
                embed.add_field(name="User ID", value=str(user_data["id"]), inline=True)

                if has_ready_group:
                    log_debug("check.eligible", username=user_data["name"], user_id=user_data["id"], group_count=len(group_configs))
                    embed.add_field(
                        name="Status",
                        value="✅ User ini sudah eligible untuk order robux instant group karena minimal ada satu group yang sudah 3 hari.",
                        inline=False,
                    )
                else:
                    log_debug(
                        "check.not_eligible",
                        username=user_data["name"],
                        user_id=user_data["id"],
                        group_count=len(group_configs),
                        earliest_available_at=format_datetime_gmt7(earliest_available_at) if earliest_available_at else "unknown",
                    )
                    status_value = "⏳ User ini belum eligible untuk order instant group."
                    if earliest_available_at:
                        status_value += f"\nEstimasi paling cepat bisa order: **{format_datetime_gmt7(earliest_available_at)}**."
                    if missing_group_ids:
                        status_value += "\nMasih ada group yang belum di-join, tapi cukup salah satu group yang siap 3 hari."
                    embed.add_field(
                        name="Status",
                        value=status_value,
                        inline=False,
                    )

                embed.add_field(name="Detail Group", value="\n\n".join(group_lines), inline=False)

                view = None
                if missing_group_ids:
                    view = discord.ui.View()
                    for idx, g_id in missing_group_ids:
                        view.add_item(
                            discord.ui.Button(
                                label=f"Join Group {idx}",
                                url=build_roblox_group_share_url(g_id),
                            )
                        )

                await send_interaction_message(interaction, embed=embed, view=view)

        except Exception as e:
            await interaction.followup.send(f"❌ Gagal cek membership Roblox: {e}")
            return

    @bot.tree.command(name="check", description="Cek apakah user Roblox sudah eligible order instant group")
    @app_commands.describe(username_roblox="Username Roblox yang mau dicek")
    async def check_slash(interaction: discord.Interaction, username_roblox: str):
        await _handle_check_groups(interaction, username_roblox, config_type="community")
        if interaction.guild and interaction.channel:
            await refresh_channel_stickies(bot, interaction.guild.id, interaction.channel.id, force=True)

    @bot.tree.command(name="check-reseller", description="Cek apakah user Roblox sudah eligible di group reseller")
    @app_commands.describe(username_roblox="Username Roblox yang mau dicek")
    async def check_reseller_slash(interaction: discord.Interaction, username_roblox: str):
        await _handle_check_groups(interaction, username_roblox, config_type="reseller")
        if interaction.guild and interaction.channel:
            await refresh_channel_stickies(bot, interaction.guild.id, interaction.channel.id, force=True)

    async def _handle_commission(interaction: discord.Interaction, username_roblox: str):
        username_clean = sanitize_roblox_username(username_roblox) or username_roblox.strip()
        log_debug(
            "commission.slash_invoked",
            author=getattr(interaction.user, "id", None),
            guild=getattr(interaction.guild, "id", None),
            username=username_clean,
        )
        if not username_clean:
            await interaction.response.send_message("❌ Username Roblox wajib diisi.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        resp = await fetch_user_commission(bot.http_session, username_clean)

        if not resp or not isinstance(resp, dict) or not resp.get("success") or not resp.get("data"):
            msg = resp.get("message") if resp and isinstance(resp, dict) and resp.get("message") else "Data komisi tidak ditemukan."
            await interaction.followup.send(f"❌ Gagal mengambil data komisi: {msg}")
            return

        data = resp["data"]
        username = data.get("username") or username_clean
        user_id = data.get("user_id")
        commission = data.get("commission", 0) or 0
        total_point = data.get("total_point") if data.get("total_point") is not None else data.get("total_points") if data.get("total_points") is not None else data.get("points") if data.get("points") is not None else data.get("point") or 0

        try:
            total_point_fmt = f"{int(total_point):,}".replace(",", ".")
        except (ValueError, TypeError):
            total_point_fmt = str(total_point)

        embed = discord.Embed(
            title="💰 Detail Komisi Roblox",
            description=f"Rincian komisi untuk user **{username}**",
            color=0x2ECC71,
        )
        embed.add_field(name="Username", value=f"`{username}`", inline=True)
        embed.add_field(name="User ID", value=str(user_id) if user_id is not None else "-", inline=True)
        embed.add_field(name="Commission", value=f"**{format_rupiah(int(commission))}**", inline=False)
        embed.add_field(name="Total Point", value=f"**{total_point_fmt}**", inline=False)
        embed.set_footer(text="MedusaBlox Commission System")

        await send_interaction_message(interaction, embed=embed)

    @bot.tree.command(name="commission", description="Cek rincian komisi user Roblox")
    @app_commands.describe(username_roblox="Username Roblox yang mau dicek komisinya")
    async def commission_slash(interaction: discord.Interaction, username_roblox: str):
        await _handle_commission(interaction, username_roblox)

    @bot.tree.command(name="commision", description="Cek rincian komisi user Roblox (alias)")
    @app_commands.describe(username_roblox="Username Roblox yang mau dicek komisinya")
    async def commision_slash(interaction: discord.Interaction, username_roblox: str):
        await _handle_commission(interaction, username_roblox)

    @bot.tree.command(name="leaderboard", description="Tampilkan leaderboard Top 10 Spender")
    async def leaderboard_slash(interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        data = await fetch_leaderboard_data(bot.http_session)
        if not data:
            await interaction.followup.send("❌ Gagal fetch data leaderboard.")
            return
        embed = build_leaderboard_embed(data, guild=interaction.guild, bot=bot)
        await interaction.followup.send(embed=embed)

    @bot.tree.command(name="giveaway", description="Cek kelolosan giveaway via input manual")
    @app_commands.describe(
        discord_user_id="User ID Discord peserta",
        roblox_username="Username Roblox peserta",
        discord_username="Username Discord peserta (opsional, untuk tampilan embed)",
    )
    async def giveaway_slash(interaction: discord.Interaction, discord_user_id: str, roblox_username: str, discord_username: Optional[str] = None):
        cleaned_user_id = "".join(char for char in (discord_user_id or "") if char.isdigit())
        roblox_username = sanitize_roblox_username(roblox_username) or roblox_username.strip()
        discord_username = discord_username.strip() if discord_username else None
        if not cleaned_user_id or not roblox_username:
            await interaction.response.send_message("❌ `discord_user_id` dan `roblox_username` wajib diisi.", ephemeral=True)
            return

        group_ids = get_configured_roblox_group_ids()
        if not group_ids or not ROBLOX_API_KEY:
            await interaction.response.send_message("❌ `ROBLOX_GROUP_IDS` atau `ROBLOX_API_KEY` belum diset di environment bot.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        numeric_user_id = int(cleaned_user_id)
        discord_member_status, member = await find_member_in_guild(bot, MEDUSABLOX_GUILD_ID, numeric_user_id)
        try:
            roblox_user = await lookup_roblox_user(bot.http_session, roblox_username)
        except Exception as e:
            await interaction.followup.send(f"❌ Gagal cek username Roblox: {e}")
            return

        group_results = []
        if roblox_user:
            for group_id in group_ids:
                membership = await get_group_membership(bot.http_session, group_id, roblox_user["id"])
                group_results.append({"group_id": group_id, "joined": bool(membership)})

        discord_ok = discord_member_status == "found"
        discord_unknown = discord_member_status == "unknown"
        roblox_ok = roblox_user is not None
        joined_group_ids = [item["group_id"] for item in group_results if item["joined"]]
        missing_group_ids = [item["group_id"] for item in group_results if not item["joined"]]
        all_groups_joined = roblox_ok and len(group_results) > 0 and not missing_group_ids

        embed = discord.Embed(title="🎁 Hasil Cek Giveaway", color=0x1A1F5E)
        embed.add_field(name="Discord User ID", value=str(numeric_user_id), inline=True)
        embed.add_field(name="Discord Username", value=discord_username or "-", inline=True)
        embed.add_field(name="Roblox Username", value=roblox_username, inline=True)

        if discord_ok:
            embed.add_field(name="Member Discord Medusablox", value=f"✅ Sudah join guild target.\nMember: {member.mention}", inline=False)
        elif discord_unknown:
            embed.add_field(name="Member Discord Medusablox", value="⚠️ Belum bisa diverifikasi otomatis saat ini.\nBot tetap berjalan tanpa `Server Members Intent`, jadi status join Discord perlu dicek manual sementara review intent masih berlangsung.", inline=False)
        else:
            embed.add_field(name="Member Discord Medusablox", value=f"❌ Belum ditemukan sebagai member guild `{MEDUSABLOX_GUILD_ID}`.", inline=False)

        if not roblox_ok:
            embed.add_field(name="Status Roblox", value="❌ Username Roblox tidak ditemukan atau terkena filter banned user.", inline=False)
        else:
            joined_text = ", ".join(f"`{group_id}`" for group_id in joined_group_ids) if joined_group_ids else "-"
            roblox_status_lines = [f"✅ Sudah join: {joined_text}"]
            if missing_group_ids:
                missing_text = ", ".join(f"`{group_id}`" for group_id in missing_group_ids)
                roblox_status_lines.append(f"❌ Belum join: {missing_text}")
            embed.add_field(name="Join Group Roblox", value="\n".join(roblox_status_lines), inline=False)

        if discord_ok and all_groups_joined:
            embed.color = 0x2ECC71
            embed.add_field(name="Status Giveaway", value="✅ Lolos pengecekan giveaway. User sudah join Discord Medusablox dan sudah join semua group Roblox yang diwajibkan.", inline=False)
        else:
            embed.color = 0xE67E22
            reasons = []
            if discord_unknown:
                reasons.append("status member Discord belum bisa diverifikasi otomatis")
            elif not discord_ok:
                reasons.append("belum join Discord Medusablox")
            if not roblox_ok:
                reasons.append("username Roblox tidak valid")
            elif missing_group_ids:
                reasons.append("belum join semua group Roblox yang diwajibkan")
            embed.add_field(name="Status Giveaway", value=f"⏳ Belum lolos pengecekan giveaway karena {', '.join(reasons) if reasons else 'syarat belum terpenuhi'}.", inline=False)

        view = None
        if (not discord_ok and not discord_unknown) or missing_group_ids:
            view = discord.ui.View()
            if not discord_ok and not discord_unknown:
                view.add_item(discord.ui.Button(label="Join Discord", url=MEDUSABLOX_DISCORD_INVITE_URL))
            for index, group_id in enumerate(missing_group_ids, start=1):
                view.add_item(discord.ui.Button(label=f"Join Group {index}", url=build_roblox_group_share_url(group_id)))

        await send_interaction_message(interaction, embed=embed, view=view)

    @bot.tree.context_menu(name="Giveaway Check")
    async def giveaway_context_menu(interaction: discord.Interaction, message: discord.Message):
        ticket_data = extract_ticket_identity(message)
        discord_user_id = ticket_data["discord_user_id"]
        discord_username = ticket_data["discord_username"]
        roblox_username = ticket_data["roblox_username"]
        if not discord_user_id or not roblox_username:
            await interaction.response.send_message("❌ Data dari message target belum lengkap. Pastikan ada `User ID` dan `Username Roblox`.", ephemeral=True)
            return

        group_ids = get_configured_roblox_group_ids()
        if not group_ids or not ROBLOX_API_KEY:
            await interaction.response.send_message("❌ `ROBLOX_GROUP_IDS` atau `ROBLOX_API_KEY` belum diset di environment bot.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        discord_member_status, member = await find_member_in_guild(bot, MEDUSABLOX_GUILD_ID, discord_user_id)
        try:
            roblox_user = await lookup_roblox_user(bot.http_session, roblox_username)
        except Exception as e:
            await interaction.followup.send(f"❌ Gagal cek username Roblox: {e}")
            return

        group_results = []
        if roblox_user:
            for group_id in group_ids:
                membership = await get_group_membership(bot.http_session, group_id, roblox_user["id"])
                group_results.append({"group_id": group_id, "joined": bool(membership)})

        discord_ok = discord_member_status == "found"
        discord_unknown = discord_member_status == "unknown"
        roblox_ok = roblox_user is not None
        joined_group_ids = [item["group_id"] for item in group_results if item["joined"]]
        missing_group_ids = [item["group_id"] for item in group_results if not item["joined"]]
        all_groups_joined = roblox_ok and len(group_results) > 0 and not missing_group_ids

        embed = discord.Embed(title="🎁 Hasil Cek Giveaway", color=0x1A1F5E)
        embed.add_field(name="Discord User ID", value=str(discord_user_id), inline=True)
        embed.add_field(name="Discord Username", value=discord_username or "-", inline=True)
        embed.add_field(name="Roblox Username", value=roblox_username, inline=True)

        if discord_ok:
            embed.add_field(name="Member Discord Medusablox", value=f"✅ Sudah join guild target.\nMember: {member.mention}", inline=False)
        elif discord_unknown:
            embed.add_field(name="Member Discord Medusablox", value="⚠️ Belum bisa diverifikasi otomatis saat ini.\nBot tetap berjalan tanpa `Server Members Intent`, jadi status join Discord perlu dicek manual sementara review intent masih berlangsung.", inline=False)
        else:
            embed.add_field(name="Member Discord Medusablox", value=f"❌ Belum ditemukan sebagai member guild `{MEDUSABLOX_GUILD_ID}`.", inline=False)

        if not roblox_ok:
            embed.add_field(name="Status Roblox", value="❌ Username Roblox tidak ditemukan atau terkena filter banned user.", inline=False)
        else:
            joined_text = ", ".join(f"`{group_id}`" for group_id in joined_group_ids) if joined_group_ids else "-"
            roblox_status_lines = [f"✅ Sudah join: {joined_text}"]
            if missing_group_ids:
                missing_text = ", ".join(f"`{group_id}`" for group_id in missing_group_ids)
                roblox_status_lines.append(f"❌ Belum join: {missing_text}")
            embed.add_field(name="Join Group Roblox", value="\n".join(roblox_status_lines), inline=False)

        if discord_ok and all_groups_joined:
            embed.color = 0x2ECC71
            embed.add_field(name="Status Giveaway", value="✅ Lolos pengecekan giveaway. User sudah join Discord Medusablox dan sudah join semua group Roblox yang diwajibkan.", inline=False)
        else:
            embed.color = 0xE67E22
            reasons = []
            if discord_unknown:
                reasons.append("status member Discord belum bisa diverifikasi otomatis")
            elif not discord_ok:
                reasons.append("belum join Discord Medusablox")
            if not roblox_ok:
                reasons.append("username Roblox tidak valid")
            elif missing_group_ids:
                reasons.append("belum join semua group Roblox yang diwajibkan")
            embed.add_field(name="Status Giveaway", value=f"⏳ Belum lolos pengecekan giveaway karena {', '.join(reasons) if reasons else 'syarat belum terpenuhi'}.", inline=False)

        view = None
        if (not discord_ok and not discord_unknown) or missing_group_ids:
            view = discord.ui.View()
            if not discord_ok and not discord_unknown:
                view.add_item(discord.ui.Button(label="Join Discord", url=MEDUSABLOX_DISCORD_INVITE_URL))
            for index, group_id in enumerate(missing_group_ids, start=1):
                view.add_item(discord.ui.Button(label=f"Join Group {index}", url=build_roblox_group_share_url(group_id)))

        await send_interaction_message(interaction, embed=embed, view=view)

    @bot.tree.command(name="order", description="Buat external order Roblox secara manual")
    @app_commands.describe(
        username="Username Roblox yang mau dibuatkan order",
        amount="Jumlah Robux, contoh: 125 atau 1k",
        region="Pilih region QRIS pembayaran: Indonesia (default) atau Luar Negeri",
    )
    @app_commands.choices(
        region=[
            app_commands.Choice(name="🇮🇩 Indonesia (QRIS Lokal)", value="indonesia"),
            app_commands.Choice(name="🌐 Luar Negeri (QRIS Foreigner)", value="luar_negeri"),
        ]
    )
    async def order_slash(
        interaction: discord.Interaction,
        username: str,
        amount: str,
        region: Optional[app_commands.Choice[str]] = None,
    ):
        if not await ensure_order_interaction_access(interaction):
            return
        username = sanitize_roblox_username(username) or username.strip()
        if not username:
            await interaction.response.send_message("❌ Username Roblox wajib diisi.", ephemeral=True)
            return
        parsed_amount = parse_robux_amount_input(amount)
        if not parsed_amount or parsed_amount <= 0:
            await interaction.response.send_message("❌ Nominal Robux tidak valid. Contoh: `125` atau `1k`.", ephemeral=True)
            return
        if parsed_amount < CALC_MIN_ROBUX:
            await interaction.response.send_message(f"❌ Minimum order adalah **{CALC_MIN_ROBUX} Robux**.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        has_tag_order = False
        if interaction.guild and isinstance(interaction.user, discord.Member):
            checked_tag, _ = await sync_member_server_tag_role(bot, interaction.user, force_rest=True, source="order_slash")
            has_tag_order = bool(checked_tag)
        try:
            order_response = await place_external_order(
                bot.http_session,
                username,
                parsed_amount,
                has_server_tag=has_tag_order,
            )
        except Exception as e:
            await interaction.followup.send(f"❌ Gagal membuat order: {e}")
            return

        if not order_response or not order_response.get("success"):
            error_message = order_response["message"] if order_response and order_response.get("message") else "Gagal membuat external order."
            await interaction.followup.send(f"❌ {error_message}")
            return

        order_data = order_response.get("data") or {}
        embed = discord.Embed(title="✅ Order berhasil dibuat", description=order_response.get("message", "External order placed successfully."), color=0x2ECC71)
        embed.add_field(name="Order Number", value=f"`{order_data.get('order_number', '-')}`", inline=True)
        embed.add_field(name="Username", value=f"`{order_data.get('username', username)}`", inline=True)
        embed.add_field(name="Amount", value=f"{order_data.get('amount', parsed_amount)} Robux", inline=True)
        embed.add_field(name="Method", value=order_data.get("method", "-"), inline=True)
        total_price_int = int(order_data.get("total_price", 0) or 0)
        discount_amount = int(order_data.get("discount_amount", 0) or 0)
        base_price = int(order_data.get("base_price", 0) or 0)
        if discount_amount > 0 and base_price > total_price_int:
            disc_pct_str = format_discount_percent(float(order_data.get("discount_percent") or 0))
            embed.add_field(
                name=f"Total Price (Diskon {disc_pct_str}%)",
                value=f"~~{format_rupiah(base_price)}~~ **{format_rupiah(total_price_int)}** *(Hemat {format_rupiah(discount_amount)})*",
                inline=True,
            )
        else:
            embed.add_field(name="Total Price", value=format_rupiah(total_price_int), inline=True)
        embed.add_field(name="Status", value=order_data.get("status", "-"), inline=True)

        order_url = (order_data.get("order_url") or "").strip().strip("`").strip()
        if order_url:
            embed.add_field(name="Order URL", value=f"[Klik untuk buka order]({order_url})", inline=False)

        avatar_url = (order_data.get("avatar") or "").strip().strip("`").strip()
        if avatar_url:
            embed.set_thumbnail(url=avatar_url)

        guild_config = get_guild_config(interaction.guild.id) if interaction.guild else None
        total_price = int(order_data.get("total_price", 0) or 0)
        if is_bank_transfer_eligible(total_price):
            embed.add_field(
                name="🏦 Alternatif Transfer Bank (≥ Rp 1.000.000)",
                value=(
                    f"Total Transfer: **{format_rupiah(total_price)}** *(Bebas biaya admin)*\n"
                    f"{format_bank_transfer_accounts_block()}"
                ),
                inline=False,
            )
        selected_qris_region = region.value if region else "indonesia"
        if selected_qris_region == "luar_negeri":
            target_qris_payload = guild_config.get("foreigner_static_qris") if guild_config else None
            region_label = "🌐 Luar Negeri"
        else:
            target_qris_payload = guild_config.get("static_qris") if guild_config else None
            region_label = "🇮🇩 Indonesia"

        has_order_qris = bool(target_qris_payload)
        if selected_qris_region == "luar_negeri" and not has_order_qris:
            embed.add_field(
                name="QRIS Luar Negeri",
                value="⚠️ QRIS Luar Negeri belum disetup di server ini. Jalankan `/qrissetup` atau pilih Indonesia.",
                inline=False,
            )
            if guild_config and guild_config.get("static_qris"):
                target_qris_payload = guild_config.get("static_qris")
                region_label = "🇮🇩 Indonesia (Fallback)"
                has_order_qris = True

        if has_order_qris and total_price > 0:
            merchant_name = (
                guild_config.get("merchant_name")
                or parse_merchant_name_from_qris_payload(target_qris_payload or "")
                or "Merchant"
            )
            try:
                qris_total = calculate_qris_total_with_admin_fee(total_price)
                qris_payload = build_dynamic_qris_payload(target_qris_payload, total_price)
                if not qris_payload:
                    raise ValueError("Format payload QRIS tidak valid.")
                qris_image = generate_qris_image(qris_payload, qris_total, merchant_name, original_amount=total_price)
                qris_file = discord.File(qris_image, filename="order_qris.png")
                embed.set_image(url="attachment://order_qris.png")
                embed.add_field(name="Region QRIS", value=region_label, inline=True)
                embed.add_field(name="QRIS Total", value=format_rupiah(qris_total), inline=True)
                copy_view = None
                if is_bank_transfer_eligible(total_price):
                    copy_view = discord.ui.View(timeout=None)
                    for b_key, b_lbl in (("bca", "Copy BCA"), ("bri", "Copy BRI"), ("seabank", "Copy SeaBank")):
                        copy_view.add_item(
                            discord.ui.Button(
                                label=b_lbl,
                                emoji="📋",
                                style=discord.ButtonStyle.secondary,
                                custom_id=f"medusa:copy_bank:{b_key}",
                            )
                        )
                    copy_view.stop()
                if copy_view is not None:
                    await interaction.followup.send(embed=embed, file=qris_file, view=copy_view)
                else:
                    await interaction.followup.send(embed=embed, file=qris_file)
                return
            except Exception as e:
                embed.add_field(name="QRIS", value=f"Gagal generate QRIS: `{e}`", inline=False)
        await interaction.followup.send(embed=embed)

    @bot.tree.command(name="dm-order", description="Buat external order Roblox dan kirim ke DM member beserta pilihan QRIS & upload bukti bayar")
    @app_commands.describe(
        username="Username Roblox yang mau dibuatkan order",
        amount="Jumlah Robux, contoh: 125 atau 1k",
        member="Pilih member tujuan DM (opsional, jika dikosongkan dikirim ke DM kamu)",
    )
    async def dm_order_slash(
        interaction: discord.Interaction,
        username: str,
        amount: str,
        member: Optional[discord.User] = None,
    ):
        if not await ensure_order_interaction_access(interaction):
            return
        username = sanitize_roblox_username(username) or username.strip()
        if not username:
            await interaction.response.send_message("❌ Username Roblox wajib diisi.", ephemeral=True)
            return
        parsed_amount = parse_robux_amount_input(amount)
        if not parsed_amount or parsed_amount <= 0:
            await interaction.response.send_message("❌ Nominal Robux tidak valid. Contoh: `125` atau `1k`.", ephemeral=True)
            return
        if parsed_amount < CALC_MIN_ROBUX:
            await interaction.response.send_message(f"❌ Minimum order adalah **{CALC_MIN_ROBUX} Robux**.", ephemeral=True)
            return

        target_user = member or interaction.user
        guild_config = get_guild_config(interaction.guild.id) if interaction.guild else None
        if not guild_config or not guild_config.get("static_qris"):
            await interaction.response.send_message(
                "❌ Konfigurasi QRIS server belum diatur. Admin perlu menjalankan `/qrissetup` terlebih dahulu.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        has_tag_dm = False
        if interaction.guild:
            target_member = interaction.guild.get_member(target_user.id)
            if target_member:
                checked_tag, _ = await sync_member_server_tag_role(bot, target_member, force_rest=True, source="dm_order")
                has_tag_dm = bool(checked_tag)
            else:
                checked_tag, _ = await check_member_has_server_tag(bot, interaction.guild, target_user, force_rest=True)
                has_tag_dm = bool(checked_tag)
        try:
            order_response = await place_external_order(
                bot.http_session,
                username,
                parsed_amount,
                has_server_tag=has_tag_dm,
            )
        except Exception as e:
            await interaction.followup.send(f"❌ Gagal membuat order: {e}")
            return

        if not order_response or not order_response.get("success"):
            error_message = (
                order_response["message"]
                if order_response and order_response.get("message")
                else "Gagal membuat external order."
            )
            await interaction.followup.send(f"❌ {error_message}")
            return

        order_data = dict(order_response.get("data") or {})
        order_data.setdefault("username", username)
        order_data.setdefault("amount", parsed_amount)
        order_data.setdefault("message", order_response.get("message", "External order placed successfully."))

        has_foreigner = bool(guild_config.get("foreigner_static_qris"))
        allow_bank = is_bank_transfer_eligible(int(order_data.get("total_price", 0) or 0))
        dm_embed = build_dm_order_embed(order_data, selected_region=None, has_qris_image=False)
        dm_view = build_dm_order_view(
            has_foreigner=has_foreigner,
            selected_region=None,
            show_upload_button=False,
            allow_bank_transfer=allow_bank,
        )

        try:
            dm_msg = await target_user.send(embed=dm_embed, view=dm_view)
        except discord.Forbidden:
            await interaction.followup.send(
                f"❌ Order `{order_data.get('order_number', '-')}` berhasil dibuat, tetapi gagal mengirim DM ke {target_user.mention} (`{target_user.name}`) karena DM dikunci/dimatikan."
            )
            return
        except Exception as e:
            await interaction.followup.send(
                f"❌ Order `{order_data.get('order_number', '-')}` berhasil dibuat, tetapi gagal mengirim DM ke {target_user.mention}: {e}"
            )
            return

        session_payload = {
            "order_number": order_data.get("order_number", "-"),
            "username": order_data.get("username", username),
            "amount": order_data.get("amount", parsed_amount),
            "method": order_data.get("method", "-"),
            "base_price": int(order_data.get("base_price", 0) or 0),
            "discount_percent": float(order_data.get("discount_percent", 0) or 0),
            "discount_amount": int(order_data.get("discount_amount", 0) or 0),
            "is_custom_rate": bool(order_data.get("is_custom_rate", False)),
            "rate_note": order_data.get("rate_note"),
            "total_price": int(order_data.get("total_price", 0) or 0),
            "status": order_data.get("status", "-"),
            "order_url": (order_data.get("order_url") or "").strip().strip("`").strip(),
            "avatar": (order_data.get("avatar") or "").strip().strip("`").strip(),
            "message": order_data.get("message", "External order placed successfully."),
            "guild_id": interaction.guild.id if interaction.guild else None,
            "channel_id": interaction.channel.id if interaction.channel else None,
            "member_id": target_user.id,
            "admin_id": interaction.user.id,
            "dm_message_id": dm_msg.id,
            "dm_channel_id": dm_msg.channel.id,
            "selected_region": None,
            "payment_uploaded": False,
        }
        save_dm_order_session(dm_msg.id, session_payload)

        total_price = int(order_data.get("total_price", 0) or 0)
        confirm_embed = discord.Embed(
            title="📨 DM Order Berhasil Dikirim",
            description=f"Detail order dan pilihan QRIS telah dikirim ke DM {target_user.mention} (`{target_user.name}`).",
            color=0x2ECC71,
        )
        confirm_embed.add_field(name="Target Member", value=f"{target_user.mention} (`{target_user.id}`)", inline=True)
        confirm_embed.add_field(name="Order Number", value=str(order_data.get("order_number", "-")), inline=True)
        confirm_embed.add_field(name="Username", value=str(order_data.get("username", username)), inline=True)
        confirm_embed.add_field(name="Amount", value=f"{order_data.get('amount', parsed_amount)} Robux", inline=True)
        confirm_embed.add_field(name="Method", value=str(order_data.get("method", "-")), inline=True)
        confirm_embed.add_field(name="Total Price", value=format_rupiah(total_price), inline=True)
        if total_price > 0:
            confirm_embed.add_field(
                name="QRIS Total",
                value=format_rupiah(calculate_qris_total_with_admin_fee(total_price)),
                inline=True,
            )
        confirm_embed.add_field(name="Status", value=str(order_data.get("status", "-")), inline=True)
        order_url = session_payload["order_url"]
        if order_url:
            confirm_embed.add_field(name="Order URL", value=f"[Klik untuk buka order]({order_url})", inline=False)
        avatar_url = session_payload["avatar"]
        if avatar_url:
            confirm_embed.set_thumbnail(url=avatar_url)

        await interaction.followup.send(embed=confirm_embed)

    @bot.tree.command(name="payment", description="Upload bukti bayar order via attachment gambar")
    @app_commands.describe(order_number="Nomor order yang ingin ditandai paid", image="Attachment screenshot bukti pembayaran")
    async def payment_slash(interaction: discord.Interaction, order_number: str, image: discord.Attachment):
        if not await ensure_order_interaction_access(interaction):
            return
        order_number = (order_number or "").strip()
        if not order_number:
            await interaction.response.send_message("❌ Order number wajib diisi.", ephemeral=True)
            return
        content_type = image.content_type or ""
        lower_name = (image.filename or "").lower()
        if not content_type.startswith("image/") and not lower_name.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            await interaction.response.send_message("❌ Attachment harus berupa gambar bukti pembayaran.", ephemeral=True)
            return
        image_url = image.url
        await interaction.response.defer(thinking=True)
        try:
            upload_response = await upload_payment_proof(bot.http_session, order_number, image_url)
        except Exception as e:
            await interaction.followup.send(f"❌ Gagal upload payment proof: {e}")
            return

        if not upload_response or not upload_response.get("success"):
            error_message = upload_response["message"] if upload_response and upload_response.get("message") else "Gagal upload payment proof."
            await interaction.followup.send(f"❌ {error_message}")
            return

        upload_data = upload_response.get("data") or {}
        embed = discord.Embed(title="✅ Payment berhasil diupload", description=upload_response.get("message", "Payment uploaded successfully."), color=0x2ECC71)
        embed.add_field(name="Order Number", value=upload_data.get("order_number", order_number), inline=True)
        embed.add_field(name="Status", value=upload_data.get("status", "done"), inline=True)
        embed.add_field(name="Image URL", value=f"[Klik untuk buka bukti bayar]({image_url})", inline=False)
        await interaction.followup.send(embed=embed)

    @bot.tree.context_menu(name="Upload Payment")
    async def payment_context_menu(interaction: discord.Interaction, message: discord.Message):
        if not await ensure_order_interaction_access(interaction):
            return
        if not get_message_image_url(message):
            await interaction.response.send_message(
                "❌ Message yang dipilih tidak punya gambar bukti pembayaran.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(PaymentContextModal(bot, message))

    @bot.tree.command(name="ratingsetup", description="Set atau hapus channel log rating/review")
    @app_commands.describe(channel="Channel tujuan log rating", action="Pilih set atau remove")
    @app_commands.choices(action=[app_commands.Choice(name="set", value="set"), app_commands.Choice(name="remove", value="remove")])
    @app_commands.default_permissions(administrator=True)
    async def rating_setup(interaction: discord.Interaction, channel: Optional[app_commands.AppCommandChannel] = None, action: Optional[app_commands.Choice[str]] = None):
        action_value = action.value if action else "set"
        if action_value == "remove":
            current_config = get_rating_log_config(interaction.guild.id)
            if not current_config:
                await interaction.response.send_message("⚠️ Channel log rating belum pernah diset.", ephemeral=True)
                return
            delete_rating_log_config(interaction.guild.id)
            old_channel = interaction.guild.get_channel(current_config["channel_id"])
            embed = discord.Embed(title="🗑️ Channel log rating berhasil dihapus", color=0xE67E22)
            embed.add_field(name="Channel Sebelumnya", value=old_channel.mention if old_channel else str(current_config["channel_id"]), inline=False)
            embed.add_field(name="Status", value="Log review/rating dimatikan untuk server ini.", inline=False)
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        if channel is None:
            await interaction.response.send_message("❌ Untuk action `set`, pilih text channel tujuan log rating.", ephemeral=True)
            return
        target_channel = resolve_text_channel(channel)
        if target_channel is None:
            await interaction.response.send_message("❌ Channel harus berupa text channel biasa, bukan forum, category, atau jenis channel lain.", ephemeral=True)
            return
        permissions = target_channel.permissions_for(interaction.guild.me)
        if not permissions.view_channel or not permissions.send_messages or not permissions.embed_links:
            await interaction.response.send_message(f"❌ Saya belum punya izin yang cukup di {target_channel.mention}. Pastikan ada izin `View Channel`, `Send Messages`, dan `Embed Links`.", ephemeral=True)
            return
        set_rating_log_config(interaction.guild.id, target_channel.id)
        embed = discord.Embed(title="✅ Channel log rating berhasil diset", color=0x2ECC71)
        embed.add_field(name="Channel", value=target_channel.mention, inline=False)
        embed.add_field(name="Kegunaan", value="Channel ini akan menerima ulasan/rating pelanggan (termasuk broadcast antar-server yang terintegrasi).", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name="rating", description="Setup Produk & Harga lalu kirim survey rating ke channel atau DM customer")
    @app_commands.describe(user="Pilih customer jika ingin mengirim survey rating langsung ke DM (opsional)")
    @app_commands.default_permissions(administrator=True)
    async def rating_command(interaction: discord.Interaction, user: Optional[discord.User] = None):
        if not interaction.guild:
            await interaction.response.send_message("❌ Command ini hanya bisa dijalankan di dalam server.", ephemeral=True)
            return
        rating_cfg = get_rating_log_config(interaction.guild.id)
        if not rating_cfg:
            await interaction.response.send_message("❌ Channel log rating belum diset. Gunakan `/ratingsetup` dulu.", ephemeral=True)
            return

        target_info = (
            f"📩 **Target saat ini:** DM ke {user.mention} (`{user.name}`)\n\n"
            if user
            else "📢 **Target saat ini:** Channel ini (atau pilih customer di dropdown pertama untuk kirim ke DM)\n\n"
        )
        setup_embed = discord.Embed(
            title="⚙️ Setup Rating Customer",
            description=(
                f"{target_info}"
                "1. *(Opsional)* Pilih **Customer** di dropdown pertama jika ingin kirim survey ke **DM**\n"
                "2. Pilih **Produk** di dropdown kedua\n"
                "3. Isi **Nominal / Harga** pada pop-up yang muncul"
            ),
            color=0x2B2D31,
        )
        await interaction.response.send_message(
            embed=setup_embed,
            view=RatingAdminProductView(target_user=user),
            ephemeral=True,
        )

    @bot.tree.command(name="manual-rating", description="Input dan kirim testimoni/rating secara manual oleh Admin")
    @app_commands.describe(buyer="Pilih customer/buyer dari member Discord (opsional, bisa juga dipilih di dropdown)")
    @app_commands.default_permissions(administrator=True)
    async def manual_rating_command(interaction: discord.Interaction, buyer: Optional[discord.User] = None):
        if not interaction.guild:
            await interaction.response.send_message("❌ Command ini hanya bisa dijalankan di dalam server.", ephemeral=True)
            return
        rating_cfg = get_rating_log_config(interaction.guild.id)
        if not rating_cfg:
            await interaction.response.send_message("❌ Channel log rating belum diset. Gunakan `/ratingsetup` dulu.", ephemeral=True)
            return

        buyer_info = (
            f"🛒 **Buyer saat ini:** {buyer.mention} (`{buyer.name}`)\n\n"
            if buyer
            else "🛒 **Buyer saat ini:** *(Belum dipilih — pilih di dropdown pertama atau ketik manual di pop-up)*\n\n"
        )
        setup_embed = discord.Embed(
            title="✍️ Input Manual Testimoni / Rating",
            description=(
                f"{buyer_info}"
                "1. *(Opsional)* Pilih **Buyer / Customer** di dropdown pertama\n"
                "2. Pilih **Rating Bintang** (default **5 Bintang**)\n"
                "3. Pilih **Produk** di dropdown ketiga untuk membuka form **Harga & Komentar** lalu langsung kirim ke channel testimoni"
            ),
            color=0x2B2D31,
        )
        await interaction.response.send_message(
            embed=setup_embed,
            view=ManualRatingSetupView(buyer=buyer),
            ephemeral=True,
        )

    @bot.tree.command(name="setrole", description="Atur role yang boleh memakai /order dan upload payment")
    @app_commands.describe(action="Pilih add, remove, atau clear", role="Role target untuk add/remove")
    @app_commands.choices(action=[app_commands.Choice(name="add", value="add"), app_commands.Choice(name="remove", value="remove"), app_commands.Choice(name="clear", value="clear")])
    @app_commands.default_permissions(administrator=True)
    async def set_role(interaction: discord.Interaction, action: app_commands.Choice[str], role: Optional[discord.Role] = None):
        current_role_ids = get_order_role_ids(interaction.guild.id)
        if action.value in ("add", "remove") and role is None:
            await interaction.response.send_message("❌ Role wajib dipilih untuk action `add` atau `remove`.", ephemeral=True)
            return
        if action.value == "clear":
            set_order_role_config(interaction.guild.id, [])
            active_roles_text = "Semua member"
            note_text = "Semua pembatasan role dihapus. Admin tetap selalu bisa memakai command."
        elif action.value == "add":
            if role.id not in current_role_ids:
                current_role_ids.append(role.id)
            set_order_role_config(interaction.guild.id, current_role_ids)
            updated_roles = get_order_roles(interaction.guild)
            active_roles_text = ", ".join(item.mention for item in updated_roles)
            note_text = f"Role {role.mention} ditambahkan ke daftar akses `/order`, `/payment`, dan `Apps > Upload Payment`."
        else:
            updated_role_ids = [role_id for role_id in current_role_ids if role_id != role.id]
            set_order_role_config(interaction.guild.id, updated_role_ids)
            updated_roles = get_order_roles(interaction.guild)
            active_roles_text = ", ".join(item.mention for item in updated_roles) if updated_roles else "Semua member"
            if role.id in current_role_ids:
                note_text = f"Role {role.mention} dihapus dari daftar akses."
            else:
                note_text = f"Role {role.mention} sebelumnya memang belum ada di daftar akses."
        embed = discord.Embed(title="✅ Role order/payment berhasil diupdate", color=0x2ECC71)
        embed.add_field(name="Action", value=action.value, inline=True)
        embed.add_field(name="Role Aktif", value=active_roles_text, inline=False)
        embed.add_field(name="Berlaku untuk", value="`/order`, `/payment`, dan `Apps > Upload Payment`", inline=False)
        embed.add_field(name="Catatan", value=note_text, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name="leaderboardset", description="Set atau remove channel auto-update leaderboard (Admin only)")
    @app_commands.describe(channel="Channel tujuan leaderboard", action="Pilih set atau remove")
    @app_commands.choices(action=[app_commands.Choice(name="set", value="set"), app_commands.Choice(name="remove", value="remove")])
    @app_commands.default_permissions(administrator=True)
    async def leaderboard_set(interaction: discord.Interaction, channel: Optional[app_commands.AppCommandChannel] = None, action: Optional[app_commands.Choice[str]] = None):
        action_value = action.value if action else "set"
        if action_value == "remove":
            current_config = get_leaderboard_config(interaction.guild.id)
            if not current_config:
                await interaction.response.send_message("⚠️ Channel leaderboard belum pernah diset.", ephemeral=True)
                return
            delete_leaderboard_config(interaction.guild.id)
            old_channel = interaction.guild.get_channel(current_config["channel_id"])
            embed = discord.Embed(title="🗑️ Leaderboard channel berhasil dihapus", color=0xE67E22)
            embed.add_field(name="Channel Sebelumnya", value=old_channel.mention if old_channel else str(current_config["channel_id"]), inline=False)
            embed.add_field(name="Status", value="Auto-update leaderboard dimatikan untuk server ini.", inline=False)
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        if channel is None:
            await interaction.response.send_message("❌ Untuk action `set`, pilih text channel tujuan leaderboard.", ephemeral=True)
            return
        target_channel = resolve_text_channel(channel)
        if target_channel is None:
            await interaction.response.send_message("❌ Channel harus berupa text channel biasa, bukan forum, category, atau jenis channel lain.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        permissions = target_channel.permissions_for(interaction.guild.me)
        if not permissions.view_channel or not permissions.send_messages or not permissions.embed_links:
            await interaction.followup.send(f"❌ Saya belum punya izin yang cukup di {target_channel.mention}. Pastikan ada izin `View Channel`, `Send Messages`, dan `Embed Links`.", ephemeral=True)
            return

        set_leaderboard_config(interaction.guild.id, target_channel.id, None)
        data = await fetch_leaderboard_data(bot.http_session)
        if not data:
            await interaction.followup.send("❌ Gagal fetch data. Channel disimpan, akan dicoba lagi 5 menit.", ephemeral=True)
            return
        embed = build_leaderboard_embed(data, guild=interaction.guild, bot=bot)
        msg = await target_channel.send(embed=embed)
        set_leaderboard_config(interaction.guild.id, target_channel.id, msg.id)
        reply_embed = discord.Embed(title="✅ Leaderboard channel berhasil diset!", color=0x2ECC71)
        reply_embed.add_field(name="Channel", value=target_channel.mention, inline=False)
        reply_embed.add_field(name="Auto-update", value="Setiap 5 menit", inline=False)
        reply_embed.add_field(name="Manual update", value="`/leaderboard-update`", inline=False)
        await interaction.followup.send(embed=reply_embed, ephemeral=True)

    @bot.tree.command(name="leaderboard-update", description="Update leaderboard sekarang (Admin only)")
    @app_commands.default_permissions(administrator=True)
    async def leaderboard_update(interaction: discord.Interaction):
        from .helpers import post_or_edit_leaderboard

        await interaction.response.defer(ephemeral=True)
        lb_cfg = get_leaderboard_config(interaction.guild.id)
        if not lb_cfg:
            await interaction.followup.send("❌ Channel leaderboard belum diset. Gunakan `/leaderboardset` dulu.", ephemeral=True)
            return
        await post_or_edit_leaderboard(bot, interaction.guild.id, get_leaderboard_config, set_leaderboard_config)
        channel = bot.get_channel(lb_cfg["channel_id"])
        embed = discord.Embed(title="✅ Leaderboard berhasil diupdate!", color=0x2ECC71)
        embed.add_field(name="Channel", value=channel.mention if channel else str(lb_cfg["channel_id"]), inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(name="merchantconfig", description="Tambah/update konfigurasi merchant (Admin only)")
    @app_commands.describe(
        merchant_code="Kode merchant (contoh: MELONZ)",
        merchant_name="Nama merchant (contoh: Melon Store)",
    )
    @app_commands.default_permissions(administrator=True)
    async def merchant_config_slash(interaction: discord.Interaction, merchant_code: str, merchant_name: str):
        code_clean = merchant_code.strip().upper()
        name_clean = merchant_name.strip()
        if not code_clean or not name_clean:
            await interaction.response.send_message("❌ `merchant_code` dan `merchant_name` wajib diisi.", ephemeral=True)
            return

        data = set_merchant_config(code_clean, name_clean)
        embed = discord.Embed(title="✅ Merchant Config Berhasil Disimpan", color=0x2ECC71)
        embed.add_field(name="Merchant Code", value=data["merchant_code"], inline=True)
        embed.add_field(name="Merchant Name", value=data["merchant_name"], inline=True)
        embed.add_field(name="Total Produk", value=str(len(data.get("products", []))), inline=True)
        embed.set_footer(text="Data disimpan di merchant_config.json")
        await interaction.response.send_message(embed=embed)

    @bot.tree.command(name="addproduct", description="Tambah/update produk ke merchant (Admin only)")
    @app_commands.describe(
        merchant_code="Kode merchant (contoh: MELONZ)",
        product_name="Nama produk",
        price="Harga produk (IDR)",
    )
    @app_commands.default_permissions(administrator=True)
    async def add_product_slash(interaction: discord.Interaction, merchant_code: str, product_name: str, price: int):
        if price <= 0:
            await interaction.response.send_message("❌ Harga produk harus lebih dari 0.", ephemeral=True)
            return

        success, msg = add_merchant_product(merchant_code, product_name, price)
        if not success:
            await interaction.response.send_message(f"❌ {msg}", ephemeral=True)
            return

        merchant_data = get_merchant(merchant_code) or {}
        embed = discord.Embed(title="✅ Produk Berhasil Disimpan", description=msg, color=0x2ECC71)
        embed.add_field(name="Merchant Code", value=merchant_code.strip().upper(), inline=True)
        embed.add_field(name="Merchant Name", value=merchant_data.get("merchant_name", "-"), inline=True)
        embed.add_field(name="Product Name", value=product_name.strip(), inline=True)
        embed.add_field(name="Price", value=format_rupiah(price), inline=True)
        embed.set_footer(text="Data diupdate ke merchant_config.json")
        await interaction.response.send_message(embed=embed)

    @add_product_slash.autocomplete("merchant_code")
    async def merchant_code_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        codes = get_merchant_codes()
        return [
            app_commands.Choice(name=f"{code}", value=code)
            for code in codes
            if current.lower() in code.lower()
        ][:25]

    @bot.tree.command(name="deleteproduct", description="Hapus produk dari merchant (Admin only)")
    @app_commands.describe(
        merchant_code="Kode merchant (contoh: MELONZ)",
        product_name="Nama produk yang ingin dihapus",
    )
    @app_commands.default_permissions(administrator=True)
    async def delete_product_slash(interaction: discord.Interaction, merchant_code: str, product_name: str):
        success, msg = delete_merchant_product(merchant_code, product_name)
        if not success:
            await interaction.response.send_message(f"❌ {msg}", ephemeral=True)
            return

        merchant_data = get_merchant(merchant_code) or {}
        embed = discord.Embed(title="🗑️ Produk Berhasil Dihapus", description=msg, color=0xE67E22)
        embed.add_field(name="Merchant Code", value=merchant_code.strip().upper(), inline=True)
        embed.add_field(name="Merchant Name", value=merchant_data.get("merchant_name", "-"), inline=True)
        embed.add_field(name="Product Name", value=product_name.strip(), inline=True)
        embed.set_footer(text="Data diupdate ke merchant_config.json")
        await interaction.response.send_message(embed=embed)

    @delete_product_slash.autocomplete("merchant_code")
    async def delete_product_merchant_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        codes = get_merchant_codes()
        return [
            app_commands.Choice(name=f"{code}", value=code)
            for code in codes
            if current.lower() in code.lower()
        ][:25]

    @delete_product_slash.autocomplete("product_name")
    async def delete_product_name_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        merchant_code = getattr(interaction.namespace, "merchant_code", "") or ""
        product_names = get_merchant_product_names(merchant_code)
        return [
            app_commands.Choice(name=p_name, value=p_name)
            for p_name in product_names
            if current.lower() in p_name.lower()
        ][:25]

    @bot.tree.command(name="ordermerchant", description="Pesan produk marketplace merchant via dialog pop-up")
    async def order_merchant_slash(interaction: discord.Interaction):
        merchants = load_merchant_config()
        if not merchants:
            await interaction.response.send_message(
                "⚠️ Belum ada merchant yang terdaftar. Gunakan `/merchantconfig` terlebih dahulu.",
                ephemeral=True,
            )
            return

        view = MarketplaceOrderView(bot, merchants)
        embed = discord.Embed(
            title="🛒 Marketplace Order",
            description="Pilih merchant dan produk yang ingin dibeli di bawah, lalu klik tombol **Lanjutkan Order** untuk mengisi nama customer.",
            color=0x1A1F5E,
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @bot.tree.command(name="paymentmerchant", description="Upload bukti bayar order marketplace merchant")
    @app_commands.describe(order_number="Nomor order (contoh: MPO-MELONZ-FMJ1WN)", image="Attachment screenshot bukti bayar")
    async def payment_merchant_slash(interaction: discord.Interaction, order_number: str, image: discord.Attachment):
        order_number = (order_number or "").strip()
        if not order_number:
            await interaction.response.send_message("❌ Order number wajib diisi.", ephemeral=True)
            return

        content_type = image.content_type or ""
        lower_name = (image.filename or "").lower()
        if not content_type.startswith("image/") and not lower_name.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            await interaction.response.send_message("❌ Attachment harus berupa gambar bukti pembayaran.", ephemeral=True)
            return

        image_url = image.url
        await interaction.response.defer(thinking=True)
        try:
            upload_response = await upload_marketplace_payment_proof(bot.http_session, order_number, image_url)
        except Exception as e:
            await interaction.followup.send(f"❌ Gagal upload payment proof: {e}")
            return

        if not upload_response or not upload_response.get("success"):
            error_message = upload_response["message"] if upload_response and upload_response.get("message") else "Gagal upload payment proof."
            await interaction.followup.send(f"❌ {error_message}")
            return

        upload_data = upload_response.get("data") or {}
        embed = discord.Embed(
            title="✅ Payment Merchant Berhasil Diupload",
            description=upload_response.get("message", "Payment uploaded successfully."),
            color=0x2ECC71,
        )
        embed.add_field(name="Order Number", value=upload_data.get("order_number", order_number), inline=True)
        embed.add_field(name="Status", value=upload_data.get("status", "done"), inline=True)
        embed.add_field(name="Image URL", value=f"[Klik untuk buka bukti bayar]({image_url})", inline=False)
        await interaction.followup.send(embed=embed)

    @bot.tree.context_menu(name="Upload Payment Merchant")
    async def payment_merchant_context_menu(interaction: discord.Interaction, message: discord.Message):
        if not get_message_image_url(message):
            await interaction.response.send_message(
                "❌ Message yang dipilih tidak punya gambar bukti pembayaran.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(PaymentMerchantContextModal(bot, message))

    @bot.tree.command(name="sendkey", description="Kirimkan license key produk via Direct Message (DM) ke user")
    @app_commands.describe(
        user="Pilih user/member target yang akan dikirimi DM",
        product="Pilih atau masukkan nama produk (contoh: Pandu Hub)",
        key="Masukkan license key",
        how_to="Instruksi cara penggunaan (Opsional)",
    )
    @app_commands.default_permissions(administrator=True)
    async def send_key_slash(
        interaction: discord.Interaction,
        user: discord.User,
        product: str,
        key: str,
        how_to: Optional[str] = None,
    ):
        await interaction.response.defer(ephemeral=True)

        product_clean = product.strip()
        key_clean = key.strip()
        how_to_clean = how_to.strip() if how_to and how_to.strip() else f"Copy key di atas, terus masukin ke {product_clean} script loader."

        embed = discord.Embed(
            title="🔑 Key Baru Untuk Kamu!",
            description=f"Kamu dapet key baru dari **{product_clean}**:",
            color=0x8A2BE2,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="🔑 Your Key",
            value=f"```\n{key_clean}\n```",
            inline=False,
        )
        embed.add_field(
            name="⌛ Valid For",
            value=product_clean,
            inline=False,
        )
        embed.add_field(
            name="📖 How to Use",
            value=how_to_clean,
            inline=False,
        )
        embed.add_field(
            name="⚠️ Important",
            value="Jangan share key ini ke siapapun!",
            inline=False,
        )
        embed.set_footer(text=f"{product_clean} • Key System")

        try:
            await user.send(embed=embed)
        except discord.Forbidden:
            await interaction.followup.send(
                f"❌ Gagal mengirim DM ke {user.mention} (`{user.name}`). User mematikan pesan DM dari anggota server.",
                ephemeral=True,
            )
            return
        except Exception as e:
            await interaction.followup.send(
                f"❌ Gagal mengirim DM ke {user.mention}: {e}",
                ephemeral=True,
            )
            return

        confirm_embed = discord.Embed(
            title="✅ Key Berhasil Dikirim!",
            description=f"Key telah berhasil dikirimkan via Direct Message (DM) ke {user.mention} (`{user.name}`).",
            color=0x2ECC71,
        )
        confirm_embed.add_field(name="Target User", value=f"{user.mention} (`{user.id}`)", inline=True)
        confirm_embed.add_field(name="Product", value=product_clean, inline=True)
        confirm_embed.add_field(name="Key", value=f"`{key_clean}`", inline=False)
        if how_to and how_to.strip():
            confirm_embed.add_field(name="How to Use (Custom)", value=how_to.strip(), inline=False)

        await interaction.followup.send(embed=confirm_embed, ephemeral=True)

    @send_key_slash.autocomplete("product")
    async def send_key_product_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        product_names = get_all_product_names()
        return [
            app_commands.Choice(name=p_name, value=p_name)
            for p_name in product_names
            if current.lower() in p_name.lower()
        ][:25]

    @bot.tree.context_menu(name="Send Key")
    async def send_key_context_menu(interaction: discord.Interaction, message: discord.Message):
        if not message.embeds:
            await interaction.response.send_message(
                "❌ Message yang dipilih tidak memiliki embed 'Marketplace Order Berhasil!'.",
                ephemeral=True,
            )
            return

        embed = message.embeds[0]
        merchant_code = ""
        product_name = ""
        customer_name = ""

        for field in embed.fields:
            if field.name == "Merchant Code":
                merchant_code = (field.value or "").strip()
            elif field.name == "Product Name":
                product_name = (field.value or "").strip()
            elif field.name == "Customer Name":
                customer_name = (field.value or "").strip()

        if not product_name and not merchant_code:
            await interaction.response.send_message(
                "❌ Gagal membaca produk/merchant dari embed pesan ini. Pastikan pesan merupakan embed 'Marketplace Order Berhasil!'.",
                ephemeral=True,
            )
            return

        merchant_data = get_merchant(merchant_code) if merchant_code else None
        merchant_name = merchant_data.get("merchant_name") if merchant_data else merchant_code

        display_prod = product_name if product_name else merchant_name
        display_merch = merchant_name if merchant_name else merchant_code

        view = SendKeyUserSelectView(bot, product_name=display_prod, merchant_name=display_merch)

        info_embed = discord.Embed(
            title="🔑 Send Key dari Order",
            description=(
                f"Berhasil membaca data order:\n"
                f"• **Produk**: `{display_prod}`\n"
                f"• **Merchant**: `{display_merch}`\n"
                f"• **Customer**: `{customer_name or '-'}`\n\n"
                f"Silakan pilih **User Target** di bawah ini untuk mengisi Key."
            ),
            color=0x8A2BE2,
        )
        await interaction.response.send_message(embed=info_embed, view=view, ephemeral=True)

    @bot.tree.command(name="profile", description="Cek profil Halloween dan total perolehan Pumpkin dari invite server")
    @app_commands.describe(user="Pilih member yang ingin dicek profilnya (opsional)")
    async def profile_slash(interaction: discord.Interaction, user: Optional[discord.Member] = None):
        if not interaction.guild:
            await interaction.response.send_message(
                "❌ Perintah ini hanya dapat digunakan di dalam server Discord.",
                ephemeral=True,
            )
            return

        bot_member = interaction.guild.me or interaction.guild.get_member(bot.user.id)
        if not bot_member or not bot_member.guild_permissions.manage_guild:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="⚠️ Izin Bot Tidak Mencukupi",
                    description=(
                        "Bot memerlukan izin **Manage Server** (`Kelola Server`) untuk membaca data undangan dan menghitung 🎃 Pumpkin.\n\n"
                        "**Solusi untuk Admin Server:**\n"
                        "1. Buka **Server Settings** > **Roles**\n"
                        "2. Berikan role bot izin **Manage Server** (Kelola Server)\n"
                        "3. Jalankan kembali `/profile`"
                    ),
                    color=0xE74C3C,
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer()

        target_member = user or interaction.user
        if isinstance(target_member, discord.User) and interaction.guild:
            resolved_member = interaction.guild.get_member(target_member.id)
            if resolved_member:
                target_member = resolved_member

        try:
            invites = await interaction.guild.invites()
        except discord.Forbidden:
            await interaction.followup.send(
                embed=discord.Embed(
                    title="⚠️ Izin Bot Tidak Mencukupi",
                    description="Bot tidak memiliki izin untuk membaca data invite di server ini. Pastikan bot memiliki izin **Manage Server**.",
                    color=0xE74C3C,
                ),
                ephemeral=True,
            )
            return
        except Exception as e:
            await interaction.followup.send(
                f"❌ Terjadi kesalahan saat membaca data invite: {e}",
                ephemeral=True,
            )
            return

        target_invites = [inv for inv in invites if inv.inviter and inv.inviter.id == target_member.id]
        total_invites = sum(inv.uses or 0 for inv in target_invites)

        inviter_totals: dict[int, int] = {}
        for inv in invites:
            if inv.inviter:
                inviter_totals[inv.inviter.id] = inviter_totals.get(inv.inviter.id, 0) + (inv.uses or 0)

        active_inviters = {uid: count for uid, count in inviter_totals.items() if count > 0}
        sorted_inviters = sorted(active_inviters.items(), key=lambda item: item[1], reverse=True)

        rank = None
        for idx, (inviter_id, _) in enumerate(sorted_inviters, start=1):
            if inviter_id == target_member.id:
                rank = idx
                break

        embed = build_halloween_profile_embed(
            guild=interaction.guild,
            member=target_member,
            total_invites=total_invites,
            active_invites=target_invites,
            rank=rank,
            total_inviters=len(sorted_inviters),
        )

        view = HalloweenProfileRefreshView(target_member=target_member, author_id=interaction.user.id)
        msg = await interaction.followup.send(embed=embed, view=view)
        view.message = msg

    @bot.tree.command(
        name="setup-autodelete",
        description="Setup auto-delete pesan yang mengandung URL & discord.gg serta role whitelist (Admin only)",
    )
    @app_commands.describe(
        ignore_role="Role whitelist yang diizinkan mengirim link/URL & discord.gg",
        action="Pilih aksi: enable (default), disable, add_role, remove_role, clear_roles, atau info",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="enable (Aktifkan Auto-Delete)", value="enable"),
            app_commands.Choice(name="disable (Matikan Auto-Delete)", value="disable"),
            app_commands.Choice(name="add_role (Tambah Role Whitelist)", value="add_role"),
            app_commands.Choice(name="remove_role (Hapus Role Whitelist)", value="remove_role"),
            app_commands.Choice(name="clear_roles (Reset Semua Role Whitelist)", value="clear_roles"),
            app_commands.Choice(name="info (Lihat Konfigurasi Saat Ini)", value="info"),
        ]
    )
    @app_commands.default_permissions(administrator=True)
    async def setup_autodelete_slash(
        interaction: discord.Interaction,
        ignore_role: Optional[discord.Role] = None,
        action: Optional[app_commands.Choice[str]] = None,
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "❌ Perintah ini hanya dapat digunakan di dalam server Discord.",
                ephemeral=True,
            )
            return

        if ignore_role is not None and (ignore_role.is_default() or ignore_role.id == interaction.guild.id):
            await interaction.response.send_message(
                "❌ Role `@everyone` tidak boleh dimasukkan ke dalam whitelist `ignore_role` karena akan mengizinkan semua member mengirim link.",
                ephemeral=True,
            )
            return

        action_val = action.value if action else "enable"
        current_cfg = get_autodelete_config(interaction.guild.id)
        enabled = current_cfg.get("enabled", False)
        role_ids = list(current_cfg.get("whitelist_role_ids") or [])

        if action_val in ("add_role", "remove_role") and ignore_role is None:
            await interaction.response.send_message(
                f"❌ Parameter `ignore_role` wajib dipilih untuk action `{action_val}`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        if action_val == "info":
            note_text = "Menampilkan konfigurasi auto-delete saat ini."
        elif action_val == "disable":
            enabled = False
            set_autodelete_config(interaction.guild.id, enabled=False, whitelist_role_ids=role_ids)
            note_text = "Fitur auto-delete pesan URL & `discord.gg` telah **dinonaktifkan** untuk server ini."
        elif action_val == "clear_roles":
            role_ids = []
            set_autodelete_config(interaction.guild.id, enabled=enabled, whitelist_role_ids=role_ids)
            note_text = "Daftar role whitelist dikosongkan. Saat ini hanya **Administrator** yang dapat mengirim link."
        elif action_val == "remove_role":
            if ignore_role.id in role_ids:
                role_ids = [rid for rid in role_ids if rid != ignore_role.id]
                set_autodelete_config(interaction.guild.id, enabled=enabled, whitelist_role_ids=role_ids)
                note_text = f"Role {ignore_role.mention} dihapus dari daftar whitelist pengiriman link."
            else:
                note_text = f"Role {ignore_role.mention} memang belum ada di daftar whitelist."
        elif action_val == "add_role":
            enabled = True
            if ignore_role.id not in role_ids:
                role_ids.append(ignore_role.id)
            set_autodelete_config(interaction.guild.id, enabled=True, whitelist_role_ids=role_ids)
            note_text = f"Auto-delete aktif dan role {ignore_role.mention} ditambahkan ke daftar whitelist."
        else:
            # Default: enable
            enabled = True
            if ignore_role and ignore_role.id not in role_ids:
                role_ids.append(ignore_role.id)
            set_autodelete_config(interaction.guild.id, enabled=True, whitelist_role_ids=role_ids)
            if ignore_role:
                note_text = (
                    f"Fitur auto-delete pesan URL & `discord.gg` berhasil **diaktifkan** "
                    f"dan role {ignore_role.mention} ditambahkan ke whitelist."
                )
            else:
                note_text = "Fitur auto-delete pesan URL & `discord.gg` berhasil **diaktifkan**."

        automod_ok, automod_msg = await sync_autodelete_automod_rule(bot, interaction.guild)

        whitelist_roles = get_autodelete_whitelist_roles(interaction.guild)
        whitelist_text = (
            ", ".join(r.mention for r in whitelist_roles)
            if whitelist_roles
            else "Hanya Administrator (Belum ada role tambahan)"
        )

        bot_member = interaction.guild.me or interaction.guild.get_member(bot.user.id)
        has_manage_messages = bool(bot_member and bot_member.guild_permissions.manage_messages)
        has_manage_guild = bool(bot_member and bot_member.guild_permissions.manage_guild)

        embed_color = 0x2ECC71 if enabled else 0xE67E22
        embed = discord.Embed(
            title="🛡️ Konfigurasi Auto-Delete Link & Discord Invite",
            color=embed_color,
        )
        embed.add_field(
            name="Status Auto-Delete",
            value="✅ Aktif" if enabled else "🔴 Nonaktif",
            inline=True,
        )
        embed.add_field(
            name="Discord AutoMod Filter",
            value=f"✅ {automod_msg}" if automod_ok else f"⚠️ {automod_msg}",
            inline=True,
        )
        embed.add_field(
            name="Target Filter",
            value="URL (`http://`, `https://`, `www.`, shortlink) & Invite (`discord.gg`, `discord.com/invite`)",
            inline=False,
        )
        embed.add_field(
            name="Ignore Role Whitelist (Bisa Kirim Link)",
            value=whitelist_text,
            inline=False,
        )
        embed.add_field(
            name="Keterangan",
            value=note_text,
            inline=False,
        )
        if not has_manage_messages or not has_manage_guild:
            missing_perms = []
            if not has_manage_messages:
                missing_perms.append("**Manage Messages** (`Kelola Pesan`)")
            if not has_manage_guild:
                missing_perms.append("**Manage Server** (`Kelola Server`)")
            embed.add_field(
                name="⚠️ Peringatan Izin Bot",
                value=f"Mohon berikan bot izin {', '.join(missing_perms)} agar filter AutoMod & penghapusan pesan otomatis berjalan maksimal.",
                inline=False,
            )

        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _handle_setup_sticky_eligible(
        interaction: discord.Interaction,
        channel: Optional[app_commands.AppCommandChannel] = None,
        action: Optional[app_commands.Choice[str]] = None,
        tipe_grup: Optional[app_commands.Choice[str]] = None,
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "❌ Perintah ini hanya dapat digunakan di dalam server Discord.",
                ephemeral=True,
            )
            return

        action_val = action.value if action else "enable"
        group_type = tipe_grup.value if tipe_grup else "community"

        if action_val == "disable":
            current_cfg = get_sticky_config(interaction.guild.id, "eligible")
            if not current_cfg:
                await interaction.response.send_message(
                    "⚠️ Sticky message **Cek Eligibilitas** belum pernah dipasang di server ini.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True)
            old_channel_id = current_cfg.get("channel_id")
            old_msg_id = current_cfg.get("message_id")
            if old_channel_id and old_msg_id:
                await delete_sticky_message_by_id(bot, old_channel_id, old_msg_id)
            delete_sticky_config(interaction.guild.id, "eligible")

            old_channel = interaction.guild.get_channel(int(old_channel_id)) if old_channel_id else None
            embed = discord.Embed(title="🗑️ Sticky Cek Eligibilitas Dimatikan", color=0xE67E22)
            embed.add_field(
                name="Channel Sebelumnya",
                value=old_channel.mention if old_channel else str(old_channel_id),
                inline=False,
            )
            embed.add_field(
                name="Status",
                value="Sticky message **Cek Eligibilitas** berhasil dihapus dan dinonaktifkan.",
                inline=False,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        target_channel = (
            resolve_text_channel(channel)
            if channel is not None
            else (interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None)
        )
        if target_channel is None:
            await interaction.response.send_message(
                "❌ Pilih text channel biasa atau jalankan command ini langsung di dalam text channel.",
                ephemeral=True,
            )
            return

        permissions = target_channel.permissions_for(interaction.guild.me)
        if not permissions.view_channel or not permissions.send_messages or not permissions.embed_links:
            await interaction.response.send_message(
                f"❌ Saya belum punya izin yang cukup di {target_channel.mention}. Pastikan ada izin `View Channel`, `Send Messages`, dan `Embed Links`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        set_sticky_config(
            interaction.guild.id,
            "eligible",
            target_channel.id,
            extra={"config_type": group_type},
        )
        msg_id = await send_sticky_message(bot, interaction.guild.id, target_channel.id, "eligible")
        if not msg_id:
            await interaction.followup.send(
                f"❌ Gagal mengirim sticky message ke {target_channel.mention}.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(title="✅ Sticky Cek Eligibilitas Aktif!", color=0x2ECC71)
        embed.add_field(name="Channel", value=target_channel.mention, inline=True)
        embed.add_field(
            name="Mode Cek",
            value="Reseller Groups (`/check-reseller`)" if group_type == "reseller" else "Community Groups (`/check`)",
            inline=True,
        )
        embed.add_field(
            name="Cara Kerja",
            value="Pesan tombol **Cek Status** akan selalu menempel (sticky) di bagian paling bawah channel dan menampilkan pop-up input Username Roblox ketika diklik.",
            inline=False,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(
        name="setup-egilible",
        description="Pasang/matikan sticky message & tombol pop-up Cek Eligibilitas (/check) (Admin only)",
    )
    @app_commands.describe(
        channel="Channel tempat sticky message dipasang (kosongkan untuk channel ini)",
        action="Pilih enable (pasang) atau disable (matikan/hapus)",
        tipe_grup="Pilih grup yang dicek: community (/check) atau reseller (/check-reseller)",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="enable (Pasang Sticky)", value="enable"),
            app_commands.Choice(name="disable (Matikan & Hapus Sticky)", value="disable"),
        ],
        tipe_grup=[
            app_commands.Choice(name="community (Default /check)", value="community"),
            app_commands.Choice(name="reseller (/check-reseller)", value="reseller"),
        ],
    )
    @app_commands.default_permissions(administrator=True)
    async def setup_egilible_slash(
        interaction: discord.Interaction,
        channel: Optional[app_commands.AppCommandChannel] = None,
        action: Optional[app_commands.Choice[str]] = None,
        tipe_grup: Optional[app_commands.Choice[str]] = None,
    ):
        await _handle_setup_sticky_eligible(interaction, channel=channel, action=action, tipe_grup=tipe_grup)

    @bot.tree.command(
        name="setup-eligible",
        description="Pasang/matikan sticky message & tombol pop-up Cek Eligibilitas (/check) (Admin only)",
    )
    @app_commands.describe(
        channel="Channel tempat sticky message dipasang (kosongkan untuk channel ini)",
        action="Pilih enable (pasang) atau disable (matikan/hapus)",
        tipe_grup="Pilih grup yang dicek: community (/check) atau reseller (/check-reseller)",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="enable (Pasang Sticky)", value="enable"),
            app_commands.Choice(name="disable (Matikan & Hapus Sticky)", value="disable"),
        ],
        tipe_grup=[
            app_commands.Choice(name="community (Default /check)", value="community"),
            app_commands.Choice(name="reseller (/check-reseller)", value="reseller"),
        ],
    )
    @app_commands.default_permissions(administrator=True)
    async def setup_eligible_slash(
        interaction: discord.Interaction,
        channel: Optional[app_commands.AppCommandChannel] = None,
        action: Optional[app_commands.Choice[str]] = None,
        tipe_grup: Optional[app_commands.Choice[str]] = None,
    ):
        await _handle_setup_sticky_eligible(interaction, channel=channel, action=action, tipe_grup=tipe_grup)

    @bot.tree.command(
        name="setup-calculate",
        description="Pasang/matikan sticky message & tombol pop-up Kalkulator Robux/IDR (/calc) (Admin only)",
    )
    @app_commands.describe(
        channel="Channel tempat sticky message dipasang (kosongkan untuk channel ini)",
        action="Pilih enable (pasang) atau disable (matikan/hapus)",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="enable (Pasang Sticky)", value="enable"),
            app_commands.Choice(name="disable (Matikan & Hapus Sticky)", value="disable"),
        ]
    )
    @app_commands.default_permissions(administrator=True)
    async def setup_calculate_slash(
        interaction: discord.Interaction,
        channel: Optional[app_commands.AppCommandChannel] = None,
        action: Optional[app_commands.Choice[str]] = None,
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "❌ Perintah ini hanya dapat digunakan di dalam server Discord.",
                ephemeral=True,
            )
            return

        action_val = action.value if action else "enable"
        if action_val == "disable":
            current_cfg = get_sticky_config(interaction.guild.id, "calculate")
            if not current_cfg:
                await interaction.response.send_message(
                    "⚠️ Sticky message **Kalkulator Harga** belum pernah dipasang di server ini.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True)
            old_channel_id = current_cfg.get("channel_id")
            old_msg_id = current_cfg.get("message_id")
            if old_channel_id and old_msg_id:
                await delete_sticky_message_by_id(bot, old_channel_id, old_msg_id)
            delete_sticky_config(interaction.guild.id, "calculate")

            old_channel = interaction.guild.get_channel(int(old_channel_id)) if old_channel_id else None
            embed = discord.Embed(title="🗑️ Sticky Kalkulator Harga Dimatikan", color=0xE67E22)
            embed.add_field(
                name="Channel Sebelumnya",
                value=old_channel.mention if old_channel else str(old_channel_id),
                inline=False,
            )
            embed.add_field(
                name="Status",
                value="Sticky message **Kalkulator Harga** berhasil dihapus dan dinonaktifkan.",
                inline=False,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        target_channel = (
            resolve_text_channel(channel)
            if channel is not None
            else (interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None)
        )
        if target_channel is None:
            await interaction.response.send_message(
                "❌ Pilih text channel biasa atau jalankan command ini langsung di dalam text channel.",
                ephemeral=True,
            )
            return

        permissions = target_channel.permissions_for(interaction.guild.me)
        if not permissions.view_channel or not permissions.send_messages or not permissions.embed_links:
            await interaction.response.send_message(
                f"❌ Saya belum punya izin yang cukup di {target_channel.mention}. Pastikan ada izin `View Channel`, `Send Messages`, dan `Embed Links`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        set_sticky_config(interaction.guild.id, "calculate", target_channel.id)
        msg_id = await send_sticky_message(bot, interaction.guild.id, target_channel.id, "calculate")
        if not msg_id:
            await interaction.followup.send(
                f"❌ Gagal mengirim sticky message ke {target_channel.mention}.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(title="✅ Sticky Kalkulator Harga Aktif!", color=0x2ECC71)
        embed.add_field(name="Channel", value=target_channel.mention, inline=True)
        embed.add_field(
            name="Cara Kerja",
            value="Pesan tombol **Calculate** akan selalu menempel (sticky) di bagian paling bawah channel dan menampilkan pop-up **Amount** + dropdown **Currency (Robux / IDR)** ketika diklik.",
            inline=False,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(name="calculate", description="Kalkulasi Robux dan IDR")
    @app_commands.describe(
        amount="Contoh: 500, 15k, atau 100000",
        currency="Pilih mata uang asal: Robux atau IDR (opsional)",
    )
    @app_commands.choices(
        currency=[
            app_commands.Choice(name="Robux", value="robux"),
            app_commands.Choice(name="IDR", value="idr"),
        ]
    )
    async def calculate_slash(
        interaction: discord.Interaction,
        amount: Optional[str] = None,
        currency: Optional[app_commands.Choice[str]] = None,
    ):
        if not amount:
            await open_calculate_modal(bot, interaction)
            return

        parsed = parse_calc_amount_with_currency(amount, currency.value if currency else None)
        if not parsed:
            await interaction.response.send_message(
                "❌ Format tidak valid. Contoh: `/calculate amount:500 currency:Robux` atau `/calculate amount:100000 currency:IDR`",
                ephemeral=True,
            )
            return

        calc_mode, num_amount = parsed
        if num_amount <= 0:
            await interaction.response.send_message("❌ Nilai harus lebih dari 0.", ephemeral=True)
            return
        if calc_mode == "robux" and num_amount < CALC_MIN_ROBUX:
            await interaction.response.send_message(
                f"❌ Minimum kalkulasi adalah **{CALC_MIN_ROBUX} Robux**.",
                ephemeral=True,
            )
            return
        has_tag_calc2 = False
        if interaction.guild and isinstance(interaction.user, discord.Member):
            checked_tag, _ = await check_member_has_server_tag(bot, interaction.guild, interaction.user, force_rest=False)
            has_tag_calc2 = bool(checked_tag)
        await interaction.response.send_message(
            embed=build_calc_result_embed(calc_mode, num_amount, has_server_tag=has_tag_calc2)
        )
        if interaction.guild and interaction.channel:
            await refresh_channel_stickies(bot, interaction.guild.id, interaction.channel.id, force=True)

    @bot.listen("on_interaction")
    async def on_sticky_and_modal_interaction(interaction: discord.Interaction):
        try:
            data = interaction.data or {}
            custom_id = data.get("custom_id", "")
            if not custom_id:
                return

            if interaction.type == discord.InteractionType.component:
                if await handle_ticket_component_interaction(bot, interaction, custom_id):
                    return
                if custom_id == STICKY_ELIGIBLE_BUTTON_ID:
                    await open_eligible_modal(bot, interaction)
                elif custom_id == STICKY_CALCULATE_BUTTON_ID:
                    await open_calculate_modal(bot, interaction)
                elif custom_id == DM_ORDER_QRIS_SELECT_ID:
                    values = data.get("values") or []
                    selected_region = values[0] if values else "indonesia"
                    session_meta = extract_dm_order_metadata_from_message(interaction.message)
                    guild_id = session_meta.get("guild_id")
                    guild_config = get_guild_config(int(guild_id)) if guild_id else None
                    total_price = int(session_meta.get("total_price", 0) or 0)
                    allow_bank = is_bank_transfer_eligible(total_price)

                    if selected_region == "bank_transfer":
                        if not allow_bank:
                            await interaction.response.send_message(
                                "❌ Transfer Bank hanya tersedia untuk transaksi minimal **Rp 1.000.000**.",
                                ephemeral=True,
                            )
                            return

                        await interaction.response.defer()
                        session_meta["selected_region"] = "bank_transfer"
                        if interaction.message:
                            session_meta["dm_message_id"] = interaction.message.id
                            session_meta["dm_channel_id"] = interaction.message.channel.id
                            save_dm_order_session(interaction.message.id, session_meta)

                        has_foreigner = bool(guild_config and guild_config.get("foreigner_static_qris"))
                        payment_uploaded = bool(session_meta.get("payment_uploaded", False))
                        updated_embed = build_dm_order_embed(
                            session_meta,
                            selected_region="bank_transfer",
                            has_qris_image=False,
                            payment_uploaded=payment_uploaded,
                        )
                        updated_view = build_dm_order_view(
                            has_foreigner=has_foreigner,
                            selected_region="bank_transfer",
                            show_upload_button=True,
                            payment_uploaded=payment_uploaded,
                            allow_bank_transfer=True,
                        )
                        await interaction.edit_original_response(
                            embed=updated_embed,
                            attachments=[],
                            view=updated_view,
                        )
                        return

                    if not guild_config or not guild_config.get("static_qris"):
                        await interaction.response.send_message(
                            "❌ Konfigurasi QRIS server tidak ditemukan.",
                            ephemeral=True,
                        )
                        return

                    if selected_region == "luar_negeri":
                        target_payload = guild_config.get("foreigner_static_qris")
                        if not target_payload:
                            await interaction.response.send_message(
                                "❌ QRIS Luar Negeri (Foreigner) belum dikonfigurasi di server ini. Silakan pilih region **Indonesia**.",
                                ephemeral=True,
                            )
                            return
                    else:
                        target_payload = guild_config.get("static_qris")

                    if total_price <= 0:
                        await interaction.response.send_message(
                            "❌ Nominal total harga order tidak valid untuk generate QRIS.",
                            ephemeral=True,
                        )
                        return

                    merchant_name = (
                        guild_config.get("merchant_name")
                        or parse_merchant_name_from_qris_payload(target_payload)
                        or "Merchant"
                    )

                    await interaction.response.defer()
                    try:
                        qris_total = calculate_qris_total_with_admin_fee(total_price)
                        qris_payload = build_dynamic_qris_payload(target_payload, total_price)
                        if not qris_payload:
                            raise ValueError("Format payload QRIS tidak valid.")
                        qris_image = generate_qris_image(
                            qris_payload,
                            qris_total,
                            merchant_name,
                            original_amount=total_price,
                        )
                        qris_file = discord.File(qris_image, filename="order_qris.png")
                    except Exception as e:
                        await interaction.followup.send(f"❌ Gagal generate QRIS: {e}", ephemeral=True)
                        return

                    session_meta["selected_region"] = selected_region
                    if interaction.message:
                        session_meta["dm_message_id"] = interaction.message.id
                        session_meta["dm_channel_id"] = interaction.message.channel.id
                        save_dm_order_session(interaction.message.id, session_meta)

                    has_foreigner = bool(guild_config.get("foreigner_static_qris"))
                    payment_uploaded = bool(session_meta.get("payment_uploaded", False))
                    updated_embed = build_dm_order_embed(
                        session_meta,
                        selected_region=selected_region,
                        has_qris_image=True,
                        payment_uploaded=payment_uploaded,
                    )
                    updated_view = build_dm_order_view(
                        has_foreigner=has_foreigner,
                        selected_region=selected_region,
                        show_upload_button=True,
                        payment_uploaded=payment_uploaded,
                        allow_bank_transfer=allow_bank,
                    )
                    await interaction.edit_original_response(
                        embed=updated_embed,
                        attachments=[qris_file],
                        view=updated_view,
                    )

                elif custom_id == DM_ORDER_UPLOAD_BUTTON_ID:
                    session_meta = extract_dm_order_metadata_from_message(interaction.message)
                    order_number = (session_meta.get("order_number") or "").strip()
                    if not order_number or order_number == "-":
                        await interaction.response.send_message(
                            "❌ Nomor order tidak ditemukan pada pesan ini.",
                            ephemeral=True,
                        )
                        return

                    if interaction.message:
                        session_meta["dm_message_id"] = interaction.message.id
                        session_meta["dm_channel_id"] = interaction.message.channel.id
                        save_dm_order_session(interaction.message.id, session_meta)

                    set_pending_dm_payment_upload(interaction.user.id, session_meta)

                    msg_id = interaction.message.id if interaction.message else 0
                    modal_opened = await open_dm_payment_modal(bot, interaction, msg_id, order_number)
                    if not modal_opened:
                        await interaction.response.send_message(
                            f"📸 Silakan kirimkan **gambar/screenshot bukti pembayaran** untuk Order `{order_number}` langsung di chat DM ini.",
                            ephemeral=True,
                        )

            elif interaction.type == discord.InteractionType.modal_submit:
                if await handle_ticket_modal_submit(bot, interaction, custom_id, data):
                    return
                if custom_id.startswith(f"{MODAL_DM_PAYMENT_PREFIX}:"):
                    parts = custom_id.split(":", 2)
                    dm_msg_id = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
                    session_meta = get_dm_order_session(dm_msg_id) if dm_msg_id else None
                    if not session_meta:
                        session_meta = get_pending_dm_payment_upload(interaction.user.id)
                    if not session_meta and interaction.message:
                        session_meta = extract_dm_order_metadata_from_message(interaction.message)
                    if not session_meta:
                        await interaction.response.send_message(
                            "❌ Data sesi order tidak ditemukan. Silakan coba lagi.",
                            ephemeral=True,
                        )
                        return

                    att_data = extract_modal_attachment(data)
                    if not att_data:
                        await interaction.response.send_message(
                            "❌ File gambar bukti pembayaran tidak ditemukan.",
                            ephemeral=True,
                        )
                        return

                    content_type = (att_data.get("content_type") or "").lower()
                    filename = (att_data.get("filename") or "").lower()
                    image_url = att_data.get("url") or att_data.get("proxy_url")
                    if not image_url or (
                        not content_type.startswith("image/")
                        and not filename.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))
                    ):
                        await interaction.response.send_message(
                            "❌ File yang diupload harus berupa gambar (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`).",
                            ephemeral=True,
                        )
                        return

                    log_debug(
                        "payment.dm_modal_submit",
                        author=getattr(interaction.user, "id", None),
                        order_number=session_meta.get("order_number"),
                        dm_message_id=dm_msg_id,
                    )
                    await interaction.response.defer(thinking=True)
                    ok, err_msg, confirm_embed = await process_dm_order_payment_upload(
                        bot,
                        user=interaction.user,
                        session_meta=session_meta,
                        image_url=image_url,
                        dm_message_id=dm_msg_id or session_meta.get("dm_message_id"),
                        dm_channel_id=interaction.channel.id if interaction.channel else session_meta.get("dm_channel_id"),
                    )
                    if not ok:
                        await interaction.followup.send(f"❌ {err_msg}")
                        return

                    await interaction.followup.send(embed=confirm_embed)
                    return

                if custom_id == MODAL_ELIGIBLE_ID:
                    values = extract_modal_values(data)
                    username_roblox = values.get("username_roblox", "")
                    config_type = "community"
                    if interaction.guild:
                        sticky_cfg = get_sticky_config(interaction.guild.id, "eligible") or {}
                        config_type = sticky_cfg.get("config_type", "community")
                    if config_type == "community" and not get_configured_roblox_groups() and get_configured_reseller_groups():
                        config_type = "reseller"

                    await _handle_check_groups(interaction, username_roblox, config_type=config_type)
                    if interaction.guild and interaction.channel:
                        await refresh_channel_stickies(bot, interaction.guild.id, interaction.channel.id, force=True)

                elif custom_id == MODAL_CALCULATE_ID:
                    values = extract_modal_values(data)
                    raw_amount = values.get("amount", "")
                    raw_currency = values.get("currency", "robux")
                    parsed = parse_calc_amount_with_currency(raw_amount, raw_currency)
                    if not parsed:
                        await interaction.response.send_message(
                            "❌ Format nominal tidak valid. Contoh input: `500`, `15000`, `50k`, atau `100rb`.",
                            ephemeral=True,
                        )
                        return

                    calc_mode, amount = parsed
                    if amount <= 0:
                        await interaction.response.send_message("❌ Nilai harus lebih dari 0.", ephemeral=True)
                        return
                    if calc_mode == "robux" and amount < CALC_MIN_ROBUX:
                        await interaction.response.send_message(
                            f"❌ Minimum kalkulasi adalah **{CALC_MIN_ROBUX} Robux**.",
                            ephemeral=True,
                        )
                        return

                    has_tag_modal = False
                    if interaction.guild and isinstance(interaction.user, discord.Member):
                        checked_tag, _ = await check_member_has_server_tag(bot, interaction.guild, interaction.user, force_rest=False)
                        has_tag_modal = bool(checked_tag)
                    await interaction.response.send_message(
                        embed=build_calc_result_embed(calc_mode, amount, has_server_tag=has_tag_modal)
                    )
                    if interaction.guild and interaction.channel:
                        await refresh_channel_stickies(bot, interaction.guild.id, interaction.channel.id, force=True)
        except Exception as e:
            log_debug("sticky.interaction_error", error=str(e))

    @bot.tree.command(
        name="ticket_panel_setup",
        description="Pasang panel tombol Self-Order Ticket MedusaBlox",
    )
    @app_commands.describe(
        channel="Channel tempat panel tombol Buka Ticket akan dikirim (default: channel ini)",
        category="Kategori tempat channel ticket baru dibuat (opsional)",
        log_channel="Channel log & transcript saat ticket ditutup (opsional)",
        title="Judul panel ticket (opsional, default ikut konfigurasi Dashboard)",
        description="Deskripsi panel ticket (opsional, default ikut konfigurasi Dashboard)",
    )
    async def ticket_panel_setup(
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        category: Optional[discord.CategoryChannel] = None,
        log_channel: Optional[discord.TextChannel] = None,
        title: Optional[str] = None,
        description: Optional[str] = None,
    ):
        if not await ensure_order_interaction_access(interaction):
            return
        if not interaction.guild:
            await interaction.response.send_message("❌ Command ini hanya untuk di dalam server.", ephemeral=True)
            return

        target_channel = channel or interaction.channel
        if not isinstance(target_channel, discord.TextChannel):
            await interaction.response.send_message("❌ Target harus berupa text channel.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        updates = {
            "enabled": True,
            "ticket_panel_channel_id": target_channel.id,
        }
        if category is not None:
            updates["ticket_category_id"] = category.id
        if log_channel is not None:
            updates["ticket_log_channel_id"] = log_channel.id
        if title and title.strip():
            updates["panel_title"] = title.strip()[:150]
        if description and description.strip():
            updates["panel_description"] = description.strip()[:1800]

        cfg = set_ticket_ai_config(interaction.guild.id, updates)

        embed_title = cfg.get("panel_title") or "🎫 Self-Order Robux — MedusaBlox"
        embed_desc = cfg.get("panel_description") or (
            "Mau top up Robux sat-set tanpa nunggu admin balas? Klik tombol **Buka Ticket Order** di bawah! ⚡\n"
            "• Bisa input nominal pakai **Robux** atau **Rupiah (IDR)** — harga langsung kehitung otomatis\n"
            "• Mau ubah nominal sebelum transfer? Tinggal klik **Ubah Order**, QRIS lama langsung dibatalkan otomatis"
        )
        work_start = cfg.get("work_hours_start", "05:00")
        work_end = cfg.get("work_hours_end", "22:00")

        embed = discord.Embed(
            title=embed_title,
            description=embed_desc,
            color=0xDE4397,
        )
        embed.set_footer(text=f"MedusaBlox Order & Support • Jam Admin: {work_start}–{work_end} WIB")
        await target_channel.send(embed=embed, view=TicketPanelView())
        await interaction.followup.send(
            f"✅ Panel Ticket (Order Robux + Support / Limited) berhasil dipasang di {target_channel.mention}.",
            ephemeral=True,
        )

    @bot.tree.command(
        name="cs_mode",
        description="Ubah cepat mode AI CS (misal saat on-duty kerjaan utama / sibuk)",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="OFF — Self-Order & Manual Admin Saja", value="OFF"),
            app_commands.Choice(name="AUTO_AFTER_HOURS — Hanya Luar Jam Admin WIB", value="AUTO_AFTER_HOURS"),
            app_commands.Choice(name="ON_DUTY_FALLBACK — Smart Fallback (Rekomendasi)", value="ON_DUTY_FALLBACK"),
            app_commands.Choice(name="ALWAYS_ON — Mode Sibuk / AI Frontliner 24x7", value="ALWAYS_ON"),
        ]
    )
    async def cs_mode(interaction: discord.Interaction, mode: app_commands.Choice[str]):
        if not await ensure_order_interaction_access(interaction):
            return
        if not interaction.guild:
            await interaction.response.send_message("❌ Command ini hanya untuk di dalam server.", ephemeral=True)
            return

        updated = set_ticket_ai_config(interaction.guild.id, {"mode": mode.value})
        await interaction.response.send_message(
            f"✅ Mode AI CS server diubah ke **`{updated['mode']}`** dan otomatis disinkronkan ke Dashboard MedusaBlox.",
            ephemeral=True,
        )

    @bot.tree.command(
        name="ai_resume",
        description="Aktifkan kembali AI CS di channel ticket ini setelah human takeover",
    )
    async def ai_resume(interaction: discord.Interaction):
        if not await ensure_order_interaction_access(interaction):
            return
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("❌ Gunakan command ini di dalam channel ticket.", ephemeral=True)
            return

        store = get_ticket_store()
        ticket = await store.get_ticket(interaction.channel.id)
        if not ticket:
            await interaction.response.send_message("❌ Channel ini bukan ticket aktif `medusa-bot`.", ephemeral=True)
            return

        draft = await store.get_draft(interaction.channel.id)
        if draft and int(draft.get("is_locked") or 0) == 1:
            await interaction.response.send_message(
                "⚠️ Draft sudah dikunci pasca bukti pembayaran — AI tidak diaktifkan kembali demi keamanan.",
                ephemeral=True,
            )
            return

        await store.update_ticket(
            interaction.channel.id,
            ai_paused=0,
            paused_by=None,
            status="COLLECTING" if ticket.get("status") == "ESCALATED_ADMIN" else ticket.get("status"),
        )
        await interaction.response.send_message("🤖 AI CS diaktifkan kembali untuk channel ticket ini.")

    @bot.tree.command(
        name="cek_tag",
        description="Cek status Server Tag MDS, klaim role Anak Medusa, & lihat benefit diskon order",
    )
    async def cek_tag_slash(interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("❌ Command ini hanya bisa digunakan di dalam server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        has_tag, status_msg = await sync_member_server_tag_role(
            bot,
            interaction.user,
            force_rest=True,
            source="cek_tag",
        )
        role = resolve_server_tag_role(interaction.guild)
        tag_disc = get_server_tag_discount_config()
        tag_enabled = bool(tag_disc.get("enabled")) and float(tag_disc.get("discount_percent") or 0) > 0
        tag_min = int(tag_disc.get("min_robux", 1000))
        tag_pct = format_discount_percent(float(tag_disc.get("discount_percent", 1.0)))
        tag_min_label = f"{tag_min:,}".replace(",", ".")

        if has_tag:
            embed = discord.Embed(
                title="🏷️ Server Tag Aktif — Anak Medusa!",
                description=f"✅ {status_msg}",
                color=0x2ECC71,
            )
        else:
            embed = discord.Embed(
                title="🏷️ Server Tag Belum Aktif",
                description=(
                    f"ℹ️ {status_msg}\n\n"
                    f"Pasang Server Tag **{interaction.guild.name}** di profil Discord kamu untuk otomatis dapat role "
                    f"**{role.mention if role else 'Anak Medusa'}** & benefit diskon order!"
                ),
                color=0xF59E0B,
            )

        if tag_enabled:
            embed.add_field(
                name="🎁 Benefit Diskon Order",
                value=f"Diskon **{tag_pct}%** otomatis untuk pembelian minimal **{tag_min_label} Robux** (Ticket, `/calc`, `/order`, `/dm-order`).",
                inline=False,
            )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(
        name="tag_sync",
        description="Sinkronkan manual role Anak Medusa untuk 1 member atau seluruh pemegang role (Admin)",
    )
    @app_commands.describe(member="Pilih member tertentu (kosongkan untuk sweep seluruh pemegang role di server)")
    async def tag_sync_slash(interaction: discord.Interaction, member: Optional[discord.Member] = None):
        if not await ensure_order_interaction_access(interaction):
            return
        if not interaction.guild:
            await interaction.response.send_message("❌ Command ini hanya untuk di dalam server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        if member:
            has_tag, msg = await sync_member_server_tag_role(bot, member, force_rest=True, source="admin_sync")
            icon = "✅" if has_tag else "ℹ️"
            await interaction.followup.send(f"{icon} **{member.mention}**: {msg}", ephemeral=True)
            return

        stats = await sync_guild_server_tag_roles(
            bot,
            interaction.guild,
            scan_recent_channels=True,
            source="admin_sync",
        )
        if not stats.get("ok"):
            await interaction.followup.send(f"❌ {stats.get('error', 'Gagal sync Server Tag.')}", ephemeral=True)
            return

        mode_label = (
            "Full Server Scan (Semua Member)"
            if stats["mode"] == "full_rest_scan"
            else "Fallback Channel Aktif (Server Members Intent OFF)"
        )
        lines = [
            f"✅ Sinkronisasi role **{stats['role_name']}** selesai!",
            f"• **Mode Scan:** `{mode_label}`",
            f"• **Total Member Dicek:** `{stats['checked']}`",
            f"• **Memakai Tag Server Ini:** `{stats['tagged_found']}`",
            f"• **Role Diberikan (+):** `{stats['added']}` | **Dicabut (-):** `{stats['removed']}` | **Sudah Terpasang:** `{stats['already_ok']}`",
        ]
        if stats.get("forbidden", 0) > 0:
            lines.append(
                f"\n⚠️ **Gagal (403 Forbidden):** Bot tidak bisa mengatur role **{stats['role_name']}** — "
                "pastikan di **Server Settings → Roles**, posisi role Bot berada **DI ATAS** role tersebut & punya izin **Manage Roles**!"
            )
        if stats.get("members_intent_missing"):
            lines.append(
                "\nℹ️ *Catatan: **Server Members Intent** masih OFF di Discord Developer Portal, sehingga bot hanya bisa scan member yang aktif di channel terbaru. "
                "Untuk scan 100% semua member server sekaligus, aktifkan **Server Members Intent** di Discord Developer Portal (lalu set `ENABLE_MEMBERS_INTENT=1` di VPS), "
                "atau arahkan member mengetik `/cek_tag`.*"
            )
        await interaction.followup.send("\n".join(lines), ephemeral=True)
