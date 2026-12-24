"""Telegram Bot command, callback, and TTS message handlers."""

from __future__ import annotations

import asyncio
import hmac
import html
import io
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ChatMemberStatus, ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import Config
from database import Database
from elevenlabs_service import ElevenLabsError, ElevenLabsService, chunk_text

logger = logging.getLogger(__name__)

VOICES_PER_PAGE = 6

ALLOWED_MEMBER_STATUSES = {
    ChatMemberStatus.MEMBER,
    ChatMemberStatus.ADMINISTRATOR,
    ChatMemberStatus.OWNER,
    "creator",
    "administrator",
    "member",
}


class BotHandlers:
    """Encapsulates all Telegram bot handlers and interactive workflows."""

    def __init__(
        self,
        config: Config,
        db: Database,
        elevenlabs: ElevenLabsService,
    ) -> None:
        self.config = config
        self.db = db
        self.elevenlabs = elevenlabs

    def register(self, app: Application) -> None:
        """Register all command, callback, message, and error handlers."""
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("help", self.cmd_help))
        app.add_handler(CommandHandler("voices", self.cmd_voices))
        app.add_handler(CommandHandler("models", self.cmd_models))
        app.add_handler(CommandHandler("settings", self.cmd_settings))
        app.add_handler(CommandHandler("quota", self.cmd_quota))
        app.add_handler(CommandHandler("account", self.cmd_quota))
        app.add_handler(CommandHandler("history", self.cmd_history))
        app.add_handler(CommandHandler("stats", self.cmd_history))
        app.add_handler(CommandHandler("tts", self.cmd_tts))
        app.add_handler(CommandHandler("myid", self.cmd_myid))
        app.add_handler(CommandHandler("id", self.cmd_myid))
        app.add_handler(CommandHandler("setadmin", self.cmd_setadmin))
        app.add_handler(CommandHandler("removeadmin", self.cmd_removeadmin))
        app.add_handler(CommandHandler("admin", self.cmd_admin))
        app.add_handler(CommandHandler("ban", self.cmd_ban))
        app.add_handler(CommandHandler("unban", self.cmd_unban))
        app.add_handler(CommandHandler("broadcast", self.cmd_broadcast))
        app.add_handler(CommandHandler("cancel", self.cmd_cancel))

        app.add_handler(CallbackQueryHandler(self.on_callback))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text_message))
        app.add_handler(
            MessageHandler(filters.ChatType.PRIVATE & ~filters.TEXT & ~filters.COMMAND, self.on_non_text)
        )
        app.add_error_handler(self.on_error)

    # --- Helpers & Access Control ---

    def _sync_user(self, update: Update) -> Optional[Dict[str, Any]]:
        user = update.effective_user
        if not user:
            return None
        return self.db.upsert_user(
            user_id=user.id,
            username=user.username or "",
            first_name=user.first_name or "",
            last_name=user.last_name or "",
        )

    @staticmethod
    async def _safe_edit(
        message: Any,
        text: str,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
        *,
        disable_web_page_preview: bool = False,
    ) -> None:
        if not message:
            return
        try:
            await message.edit_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            raise

    async def _is_user_subscribed(self, context: ContextTypes.DEFAULT_TYPE, user_id: int) -> Tuple[bool, str]:
        """Check channel membership via Telegram getChatMember API. Returns (ok, error_reason)."""
        chat_id, _, _ = self.db.get_required_channel_info()
        try:
            member = await context.bot.get_chat_member(chat_id=chat_id, user_id=user_id)
            status = str(member.status)
            if status in ALLOWED_MEMBER_STATUSES:
                return True, ""
            if status == str(ChatMemberStatus.RESTRICTED) and getattr(member, "is_member", False):
                return True, ""
            return False, ""
        except TelegramError as exc:
            logger.error("getChatMember failed for chat=%s user=%s: %s", chat_id, user_id, exc)
            return False, str(exc)

    def _forced_sub_prompt(self) -> Tuple[str, InlineKeyboardMarkup]:
        _, channel_url, channel_label = self.db.get_required_channel_info()
        text = f"استخدام البوت مجاني، اشترك في الصفحة أولاً للاستمرار: {channel_url}"
        keyboard = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(f"📢 اشترك في الصفحة ({channel_label})", url=channel_url)],
                [InlineKeyboardButton("تحقق من الاشتراك", callback_data="sub:check")],
            ]
        )
        return text, keyboard

    async def _ensure_access(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        from_callback: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Verify user is not banned and passes the forced subscription gate."""
        user_record = self._sync_user(update)
        if not user_record:
            return None

        user_id = int(user_record["user_id"])
        is_admin = self.db.is_admin(user_id)

        if not is_admin and user_record.get("is_banned"):
            ban_msg = "🚫 تم حظر حسابك من استخدام هذا البوت."
            if from_callback and update.callback_query:
                await update.callback_query.answer(ban_msg, show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text(ban_msg)
            return None

        if not is_admin and self.db.is_forced_sub_enabled():
            is_sub, err = await self._is_user_subscribed(context, user_id)
            if not is_sub:
                msg, kb = self._forced_sub_prompt()
                if from_callback and update.callback_query:
                    if err:
                        await update.callback_query.answer(
                            "⚠️ تعذر التحقق من الاشتراك حالياً، تأكد من انضمامك وحاول مجدداً.",
                            show_alert=True,
                        )
                    else:
                        await update.callback_query.answer(
                            "❌ يجب الاشتراك في الصفحة أولاً للاستمرار.",
                            show_alert=True,
                        )
                    if update.callback_query.message:
                        try:
                            await update.callback_query.message.edit_text(
                                msg, reply_markup=kb, disable_web_page_preview=True
                            )
                        except TelegramError:
                            await update.callback_query.message.reply_text(
                                msg, reply_markup=kb, disable_web_page_preview=True
                            )
                elif update.effective_message:
                    await update.effective_message.reply_text(
                        msg, reply_markup=kb, disable_web_page_preview=True
                    )
                return None

        return user_record

    async def _resolve_user_voice(self, user_record: Dict[str, Any]) -> Tuple[str, str]:
        voice_id = user_record.get("selected_voice_id") or ""
        voice_name = user_record.get("selected_voice_name") or ""
        if voice_id and voice_name:
            return voice_id, voice_name
        try:
            default_id, default_name = await asyncio.to_thread(self.elevenlabs.resolve_default_voice)
            self.db.set_user_voice(int(user_record["user_id"]), default_id, default_name)
            return default_id, default_name
        except ElevenLabsError:
            return voice_id or "21m00Tcm4TlvDq8ikWAM", voice_name or "Rachel"

    def _main_menu_markup(self, is_admin: bool) -> InlineKeyboardMarkup:
        rows = [
            [
                InlineKeyboardButton("🎙️ الأصوات / Voices", callback_data="menu:voices:0"),
                InlineKeyboardButton("🧠 الموديل / Model", callback_data="menu:models"),
            ],
            [
                InlineKeyboardButton("🎛️ إعدادات الصوت", callback_data="menu:settings"),
                InlineKeyboardButton("📊 سجلي وإحصائياتي", callback_data="menu:history"),
            ],
            [
                InlineKeyboardButton("💳 رصيد ElevenLabs", callback_data="menu:quota"),
                InlineKeyboardButton("❓ المساعدة", callback_data="menu:help"),
            ],
        ]
        if is_admin:
            rows.append([InlineKeyboardButton("🛡️ لوحة الإدارة / Admin", callback_data="adm:home")])
        return InlineKeyboardMarkup(rows)

    async def _render_main_menu(
        self,
        user_record: Dict[str, Any],
    ) -> Tuple[str, InlineKeyboardMarkup]:
        user_id = int(user_record["user_id"])
        is_admin = self.db.is_admin(user_id)
        voice_id, voice_name = await self._resolve_user_voice(user_record)
        model_id = user_record.get("selected_model_id") or self.config.default_model_id
        first_name = html.escape(user_record.get("first_name") or "صديقي")

        text = (
            f"👋 أهلاً بك <b>{first_name}</b> في بوت تحويل النص إلى صوت!\n"
            f"🤖 <b>@{html.escape(self.config.bot_username)}</b>\n\n"
            f"✍️ <b>أرسل أي نص الآن</b> (بالعربية أو الإنجليزية أو الفرنسية وغيرها) وسأحوله فوراً إلى ملف صوتي MP3.\n\n"
            f"⚙️ <b>إعداداتك الحالية:</b>\n"
            f"• 🎙️ الصوت: <code>{html.escape(voice_name)}</code>\n"
            f"• 🧠 الموديل: <code>{html.escape(model_id)}</code>\n"
            f"• 🎛️ الثبات: <code>{user_record['stability']:.2f}</code> | "
            f"التشابه: <code>{user_record['similarity_boost']:.2f}</code> | "
            f"الأسلوب: <code>{user_record['style']:.2f}</code>\n"
            f"• 🔊 Speaker Boost: <code>{'مفعّل' if user_record['use_speaker_boost'] else 'معطّل'}</code>"
        )
        return text, self._main_menu_markup(is_admin)

    # --- Commands ---

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = await self._ensure_access(update, context)
        if not user_record or not update.effective_message:
            return
        self.db.clear_user_state(int(user_record["user_id"]))
        text, kb = await self._render_main_menu(user_record)
        await update.effective_message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb
        )

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = await self._ensure_access(update, context)
        if not user_record or not update.effective_message:
            return
        text, kb = self._help_content()
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    def _help_content(self) -> Tuple[str, InlineKeyboardMarkup]:
        text = (
            "❓ <b>دليل استخدام البوت</b>\n\n"
            "1️⃣ أرسل أي نص مباشرة ليتم تحويله إلى ملف صوتي MP3.\n"
            "2️⃣ النصوص الطويلة يتم تقسيمها تلقائياً إلى أجزاء آمنة وإرسالها بالترتيب.\n"
            f"3️⃣ الحد الأقصى للرسالة الواحدة: <code>{self.config.max_text_length:,}</code> حرف.\n\n"
            "📌 <b>الأوامر المتاحة:</b>\n"
            "• /start — القائمة الرئيسية\n"
            "• /voices — اختيار الصوت ومعاينته\n"
            "• /models — اختيار موديل التحويل\n"
            "• /settings — ضبط Stability / Similarity / Style / Boost\n"
            "• /quota — فحص رصيد ElevenLabs المتبقي\n"
            "• /history — إحصائياتك وآخر التحويلات\n"
            "• /tts &lt;نص&gt; — تحويل نص عبر الأمر\n"
            "• /myid — عرض معرّف تيليجرام الرقمي الخاص بك\n"
            "• /admin — لوحة تحكم الأدمن"
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ القائمة الرئيسية", callback_data="menu:home")]])
        return text, kb

    async def cmd_voices(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = await self._ensure_access(update, context)
        if not user_record or not update.effective_message:
            return
        text, kb = await self._voices_view(user_record, page=0)
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async def cmd_models(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = await self._ensure_access(update, context)
        if not user_record or not update.effective_message:
            return
        text, kb = await self._models_view(user_record)
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async def cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = await self._ensure_access(update, context)
        if not user_record or not update.effective_message:
            return
        text, kb = self._settings_view(user_record)
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async def cmd_quota(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = await self._ensure_access(update, context)
        if not user_record or not update.effective_message:
            return
        text, kb = await self._quota_view()
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async def cmd_history(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = await self._ensure_access(update, context)
        if not user_record or not update.effective_message:
            return
        text, kb = self._history_view(user_record)
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async def cmd_tts(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = await self._ensure_access(update, context)
        if not user_record or not update.effective_message:
            return
        raw_text = " ".join(context.args or []).strip()
        if not raw_text:
            await update.effective_message.reply_text(
                "✍️ اكتب النص بعد الأمر، مثال:\n<code>/tts مرحباً بكم في البوت الصوتي</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        await self._process_tts(update, context, user_record, raw_text)

    async def cmd_myid(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = self._sync_user(update)
        if not user_record or not update.effective_message:
            return
        uid = int(user_record["user_id"])
        is_adm = self.db.is_admin(uid)
        await update.effective_message.reply_text(
            f"🆔 معرّفك الرقمي (Telegram ID): <code>{uid}</code>\n"
            f"🛡️ صلاحية الأدمن: <b>{'نعم ✅' if is_adm else 'لا'}</b>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_setadmin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = self._sync_user(update)
        if not user_record or not update.effective_message:
            return
        sender_id = int(user_record["user_id"])
        all_admins = self.db.get_all_admin_ids()
        arg = (context.args[0].strip() if context.args else "")

        # Case 1: Sender is already an admin -> promote another numeric ID
        if self.db.is_admin(sender_id):
            if not arg:
                admins_fmt = ", ".join(f"<code>{a}</code>" for a in all_admins) or "لا يوجد"
                await update.effective_message.reply_text(
                    f"🛡️ الأدمن الحاليون: {admins_fmt}\n\n"
                    f"لإضافة أدمن جديد:\n<code>/setadmin 123456789</code>\n"
                    f"لإزالة أدمن من قاعدة البيانات:\n<code>/removeadmin 123456789</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            if not arg.lstrip("-").isdigit():
                await update.effective_message.reply_text("❌ يرجى إدخال رقم Telegram ID صحيح.")
                return
            target_id = int(arg)
            updated = self.db.add_admin_id(target_id)
            await update.effective_message.reply_text(
                f"✅ تمت إضافة <code>{target_id}</code> كأدمن.\n"
                f"إجمالي الأدمن: <code>{len(updated)}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        # Case 2: Bootstrap mode when no admins exist yet
        if not all_admins:
            if arg and hmac.compare_digest(arg, self.config.admin_setup_key):
                self.db.add_admin_id(sender_id)
                await update.effective_message.reply_text(
                    f"✅ تم تفعيلك كأدمن للبوت بنجاح!\n"
                    f"🆔 ID: <code>{sender_id}</code>\n"
                    f"استخدم /admin لفتح لوحة التحكم.",
                    parse_mode=ParseMode.HTML,
                )
                return
            await update.effective_message.reply_text(
                f"🆔 معرّفك الرقمي هو: <code>{sender_id}</code>\n\n"
                f"لا يوجد أي أدمن مفعّل حالياً. لتفعيل نفسك:\n"
                f"1️⃣ أضف <code>ADMIN_IDS={sender_id}</code> في متغيرات البيئة على Render، أو\n"
                f"2️⃣ أرسل: <code>/setadmin &lt;ADMIN_SETUP_KEY&gt;</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        # Case 3: Unauthorized non-admin when admins already exist
        await update.effective_message.reply_text(
            f"⛔ هذا الأمر مخصص للأدمن فقط.\nمعرّفك الرقمي: <code>{sender_id}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_removeadmin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = self._sync_user(update)
        if not user_record or not update.effective_message:
            return
        sender_id = int(user_record["user_id"])
        if not self.db.is_admin(sender_id):
            await update.effective_message.reply_text("⛔ هذا الأمر مخصص للأدمن فقط.")
            return
        if not context.args or not context.args[0].lstrip("-").isdigit():
            await update.effective_message.reply_text(
                "الاستخدام: <code>/removeadmin 123456789</code>", parse_mode=ParseMode.HTML
            )
            return
        target_id = int(context.args[0])
        if target_id in self.config.admin_ids:
            await update.effective_message.reply_text(
                "⚠️ هذا المعرّف معرّف في متغير البيئة ADMIN_IDS ولا يمكن حذفه من البوت."
            )
            return
        self.db.remove_admin_id(target_id)
        await update.effective_message.reply_text(
            f"✅ تمت إزالة <code>{target_id}</code> من قائمة الأدمن.", parse_mode=ParseMode.HTML
        )

    async def cmd_admin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = self._sync_user(update)
        if not user_record or not update.effective_message:
            return
        uid = int(user_record["user_id"])
        if not self.db.is_admin(uid):
            await update.effective_message.reply_text(
                f"⛔ هذه اللوحة مخصصة للأدمن فقط.\n"
                f"معرّفك الرقمي: <code>{uid}</code>\n"
                f"أضف المعرّف إلى <code>ADMIN_IDS</code> أو استخدم /setadmin.",
                parse_mode=ParseMode.HTML,
            )
            return
        self.db.clear_user_state(uid)
        text, kb = self._admin_home_view()
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async def cmd_ban(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._cmd_ban_toggle(update, context, ban=True)

    async def cmd_unban(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._cmd_ban_toggle(update, context, ban=False)

    async def _cmd_ban_toggle(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, *, ban: bool
    ) -> None:
        user_record = self._sync_user(update)
        if not user_record or not update.effective_message:
            return
        if not self.db.is_admin(int(user_record["user_id"])):
            await update.effective_message.reply_text("⛔ للأدمن فقط.")
            return
        if not context.args:
            cmd = "/ban" if ban else "/unban"
            await update.effective_message.reply_text(
                f"الاستخدام: <code>{cmd} &lt;user_id | @username&gt;</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        target = self._resolve_or_create_target_user(context.args[0])
        if not target:
            await update.effective_message.reply_text("❌ لم يتم العثور على المستخدم.")
            return
        tid = int(target["user_id"])
        if ban and self.db.is_admin(tid):
            await update.effective_message.reply_text("⚠️ لا يمكن حظر حساب أدمن.")
            return
        self.db.set_user_banned(tid, ban)
        label = "حظر" if ban else "فك حظر"
        await update.effective_message.reply_text(
            f"✅ تم {label} المستخدم <code>{tid}</code>.", parse_mode=ParseMode.HTML
        )

    async def cmd_broadcast(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = self._sync_user(update)
        if not user_record or not update.effective_message:
            return
        uid = int(user_record["user_id"])
        if not self.db.is_admin(uid):
            await update.effective_message.reply_text("⛔ للأدمن فقط.")
            return
        raw_msg = update.effective_message.text or ""
        parts = raw_msg.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            self.db.set_user_state(uid, "adm_bcast_wait")
            await update.effective_message.reply_text(
                "📢 أرسل الآن نص الرسالة التي تريد بثها لجميع المستخدمين (أو أرسل /cancel للإلغاء)."
            )
            return
        await self._prompt_broadcast_confirm(update.effective_message, uid, parts[1].strip())

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = self._sync_user(update)
        if not user_record or not update.effective_message:
            return
        self.db.clear_user_state(int(user_record["user_id"]))
        await update.effective_message.reply_text("✅ تم إلغاء العملية الحالية.")

    # --- Views ---

    async def _voices_view(
        self, user_record: Dict[str, Any], page: int = 0, force_refresh: bool = False
    ) -> Tuple[str, InlineKeyboardMarkup]:
        try:
            voices = await asyncio.to_thread(self.elevenlabs.list_voices, force_refresh)
        except ElevenLabsError as exc:
            return (
                f"❌ تعذر جلب قائمة الأصوات من ElevenLabs:\n<code>{html.escape(exc.message)}</code>",
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ رجوع", callback_data="menu:home")]]),
            )

        if not voices:
            return (
                "⚠️ لا توجد أصوات متاحة في حساب ElevenLabs حالياً.",
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ رجوع", callback_data="menu:home")]]),
            )

        total_pages = max(1, (len(voices) + VOICES_PER_PAGE - 1) // VOICES_PER_PAGE)
        page = max(0, min(page, total_pages - 1))
        start = page * VOICES_PER_PAGE
        slice_voices = voices[start : start + VOICES_PER_PAGE]
        selected_id = user_record.get("selected_voice_id") or ""

        lines = [
            f"🎙️ <b>اختر الصوت المناسب</b> (صفحة {page + 1}/{total_pages} — الإجمالي {len(voices)})",
            "",
        ]
        buttons: List[List[InlineKeyboardButton]] = []
        for idx, v in enumerate(slice_voices):
            vid = v["voice_id"]
            is_sel = vid == selected_id
            mark = "✅ " if is_sel else ""
            labels = v.get("labels") or {}
            tag_parts = [str(labels.get(k)) for k in ("accent", "gender", "language") if labels.get(k)]
            tag = f" ({', '.join(tag_parts[:2])})" if tag_parts else ""
            lines.append(f"• {mark}<b>{html.escape(v['name'])}</b>{html.escape(tag)}")

            cb_select = f"v:s:{vid}" if len(f"v:s:{vid}") <= 64 else f"v:i:{start + idx}"
            row = [InlineKeyboardButton(f"{mark}{v['name']}{tag}"[:48], callback_data=cb_select)]
            if v.get("preview_url"):
                cb_prev = f"v:p:{vid}" if len(f"v:p:{vid}") <= 64 else f"v:pi:{start + idx}"
                row.append(InlineKeyboardButton("🔊 معاينة", callback_data=cb_prev))
            buttons.append(row)

        nav: List[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀️ السابق", callback_data=f"menu:voices:{page - 1}"))
        nav.append(InlineKeyboardButton("🔄 تحديث", callback_data=f"v:ref:{page}"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("التالي ▶️", callback_data=f"menu:voices:{page + 1}"))
        buttons.append(nav)
        buttons.append([InlineKeyboardButton("⬅️ القائمة الرئيسية", callback_data="menu:home")])

        return "\n".join(lines), InlineKeyboardMarkup(buttons)

    async def _models_view(
        self, user_record: Dict[str, Any], force_refresh: bool = False
    ) -> Tuple[str, InlineKeyboardMarkup]:
        models = await asyncio.to_thread(self.elevenlabs.list_models, force_refresh)
        selected_model = user_record.get("selected_model_id") or self.config.default_model_id

        lines = ["🧠 <b>اختر موديل ElevenLabs</b>", ""]
        buttons: List[List[InlineKeyboardButton]] = []
        for idx, m in enumerate(models[:10]):
            mid = m["model_id"]
            is_sel = mid == selected_model
            mark = "✅ " if is_sel else ""
            desc = m.get("description") or ""
            short_desc = desc[:75] + ("..." if len(desc) > 75 else "")
            lines.append(f"{mark}<b>{html.escape(m['name'])}</b> (<code>{html.escape(mid)}</code>)")
            if short_desc:
                lines.append(f"  <i>{html.escape(short_desc)}</i>")
            buttons.append(
                [InlineKeyboardButton(f"{mark}{m['name']} ({mid})"[:56], callback_data=f"m:i:{idx}")]
            )

        buttons.append(
            [
                InlineKeyboardButton("🔄 تحديث الموديلات", callback_data="m:ref"),
                InlineKeyboardButton("⬅️ القائمة الرئيسية", callback_data="menu:home"),
            ]
        )
        return "\n".join(lines), InlineKeyboardMarkup(buttons)

    def _settings_view(self, user_record: Dict[str, Any]) -> Tuple[str, InlineKeyboardMarkup]:
        stab = float(user_record.get("stability", 0.5))
        sim = float(user_record.get("similarity_boost", 0.75))
        style = float(user_record.get("style", 0.0))
        boost = bool(user_record.get("use_speaker_boost", 1))

        text = (
            "🎛️ <b>إعدادات الصوت المتقدمة (Voice Settings)</b>\n\n"
            f"• <b>Stability (الثبات):</b> <code>{stab:.2f}</code>\n"
            "  <i>قيمة أعلى = نبرة أثبت وأقل تقلباً، قيمة أقل = تعبير أكثر.</i>\n"
            f"• <b>Similarity Boost (التشابه):</b> <code>{sim:.2f}</code>\n"
            "  <i>يرفع وضوح وتشابه الصوت مع الصوت الأصلي.</i>\n"
            f"• <b>Style (الأسلوب):</b> <code>{style:.2f}</code>\n"
            "  <i>يزيد المبالغة التعبيرية (يعمل أساساً مع Multilingual v2).</i>\n"
            f"• <b>Speaker Boost:</b> <code>{'مفعّل ✅' if boost else 'معطّل ❌'}</code>"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("➖ Stability", callback_data="s:adj:stability:-0.1"),
                    InlineKeyboardButton(f"{stab:.2f}", callback_data="noop"),
                    InlineKeyboardButton("➕ Stability", callback_data="s:adj:stability:+0.1"),
                ],
                [
                    InlineKeyboardButton("➖ Similarity", callback_data="s:adj:similarity_boost:-0.1"),
                    InlineKeyboardButton(f"{sim:.2f}", callback_data="noop"),
                    InlineKeyboardButton("➕ Similarity", callback_data="s:adj:similarity_boost:+0.1"),
                ],
                [
                    InlineKeyboardButton("➖ Style", callback_data="s:adj:style:-0.1"),
                    InlineKeyboardButton(f"{style:.2f}", callback_data="noop"),
                    InlineKeyboardButton("➕ Style", callback_data="s:adj:style:+0.1"),
                ],
                [
                    InlineKeyboardButton(
                        f"🔊 Speaker Boost: {'ON ✅' if boost else 'OFF ❌'}",
                        callback_data="s:boost",
                    )
                ],
                [
                    InlineKeyboardButton("⚖️ متوازن", callback_data="s:pre:bal"),
                    InlineKeyboardButton("🎭 تعبيري", callback_data="s:pre:exp"),
                    InlineKeyboardButton("🧘 ثابت", callback_data="s:pre:stb"),
                ],
                [
                    InlineKeyboardButton("🔄 إعادة ضبط", callback_data="s:reset"),
                    InlineKeyboardButton("⬅️ الرئيسية", callback_data="menu:home"),
                ],
            ]
        )
        return text, kb

    async def _quota_view(self) -> Tuple[str, InlineKeyboardMarkup]:
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 تحديث الرصيد", callback_data="menu:quota"),
                    InlineKeyboardButton("⬅️ الرئيسية", callback_data="menu:home"),
                ]
            ]
        )
        try:
            sub = await asyncio.to_thread(self.elevenlabs.get_user_subscription)
            user_info: Dict[str, Any] = {}
            try:
                user_info = await asyncio.to_thread(self.elevenlabs.get_user_info)
            except ElevenLabsError:
                pass

            tier = str(sub.get("tier", "unknown"))
            status = str(sub.get("status", "active"))
            used = int(sub.get("character_count", 0) or 0)
            limit = int(sub.get("character_limit", 0) or 0)
            remaining = max(0, limit - used)
            pct = round((used / limit) * 100, 1) if limit > 0 else 0.0
            reset_unix = sub.get("next_character_count_reset_unix")
            reset_str = (
                datetime.fromtimestamp(int(reset_unix), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                if reset_unix
                else "غير متاح"
            )
            voice_limit = sub.get("voice_limit", sub.get("maximum_voice_add_add_voice", "-"))
            first_name = user_info.get("first_name") or ""
            account_line = f"• 👤 الاسم: <code>{html.escape(str(first_name))}</code>\n" if first_name else ""

            text = (
                "💳 <b>حالة حساب ورصيد ElevenLabs</b>\n\n"
                f"{account_line}"
                f"• 🏷️ الخطة: <code>{html.escape(tier)}</code> ({html.escape(status)})\n"
                f"• 📉 المستهلك: <code>{used:,}</code> / <code>{limit:,}</code> حرف ({pct}%)\n"
                f"• ✅ المتبقي: <code>{remaining:,}</code> حرف\n"
                f"• 🗓️ تجديد الرصيد: <code>{html.escape(reset_str)}</code>\n"
                f"• 🎙️ حد الأصوات المضافة: <code>{html.escape(str(voice_limit))}</code>"
            )
            return text, kb
        except ElevenLabsError as exc:
            return (
                f"⚠️ تعذر جلب بيانات الاشتراك من ElevenLabs:\n<code>{html.escape(exc.message)}</code>",
                kb,
            )

    def _history_view(self, user_record: Dict[str, Any]) -> Tuple[str, InlineKeyboardMarkup]:
        uid = int(user_record["user_id"])
        history = self.db.get_user_history(uid, limit=8)
        lines = [
            "📊 <b>إحصائياتك وسجل التحويلات</b>",
            "",
            f"• 🎙️ إجمالي التحويلات الناجحة: <code>{user_record.get('total_conversions', 0):,}</code>",
            f"• 🔤 إجمالي الأحرف المحوّلة: <code>{user_record.get('total_characters', 0):,}</code>",
            f"• 📅 تاريخ الانضمام: <code>{html.escape(str(user_record.get('joined_at', ''))[:10])}</code>",
            "",
            "🕘 <b>آخر التحويلات:</b>",
        ]
        if not history:
            lines.append("<i>لم تقم بأي تحويل بعد. أرسل أي نص للبدء!</i>")
        else:
            for item in history:
                icon = "✅" if item["status"] == "success" else "❌"
                preview = html.escape(item["text_preview"][:45])
                date_short = str(item["created_at"])[:16].replace("T", " ")
                lines.append(
                    f"{icon} [{date_short}] {item['char_count']} حرف | "
                    f"<code>{html.escape(item['voice_name'] or item['voice_id'])}</code>\n"
                    f"   «{preview}»"
                )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ القائمة الرئيسية", callback_data="menu:home")]])
        return "\n".join(lines), kb

    def _admin_home_view(self) -> Tuple[str, InlineKeyboardMarkup]:
        stats = self.db.get_stats()
        _, channel_url, channel_label = self.db.get_required_channel_info()
        forced_on = self.db.is_forced_sub_enabled()
        admins_count = len(self.db.get_all_admin_ids())

        text = (
            "🛡️ <b>لوحة تحكم الأدمن</b>\n\n"
            f"👥 <b>المستخدمون:</b> <code>{stats['total_users']:,}</code>\n"
            f"• نشط (24 ساعة): <code>{stats['active_24h']:,}</code> | (7 أيام): <code>{stats['active_7d']:,}</code>\n"
            f"• محظورون: <code>{stats['banned_users']:,}</code>\n\n"
            f"🎙️ <b>تحويلات TTS:</b> <code>{stats['total_conversions']:,}</code> (اليوم: {stats['today_conversions']:,})\n"
            f"🔤 <b>الأحرف المستهلكة:</b> <code>{stats['total_characters']:,}</code> (اليوم: {stats['today_characters']:,})\n"
            f"⚠️ <b>محاولات فاشلة:</b> <code>{stats['failed_conversions']:,}</code>\n\n"
            f"🔒 <b>الاشتراك الإجباري:</b> <b>{'مفعّل ✅' if forced_on else 'معطّل ❌'}</b>\n"
            f"📢 <b>القناة المطلوبة:</b> {html.escape(channel_label)} ({html.escape(channel_url)})\n"
            f"👮 <b>عدد الأدمن:</b> <code>{admins_count}</code>"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 تحديث", callback_data="adm:home"),
                    InlineKeyboardButton("🩺 فحص ElevenLabs", callback_data="adm:el"),
                ],
                [
                    InlineKeyboardButton("📢 بث رسالة للجميع", callback_data="adm:bcast"),
                    InlineKeyboardButton("🚫 حظر / فك حظر", callback_data="adm:ban"),
                ],
                [
                    InlineKeyboardButton("📣 تغيير القناة", callback_data="adm:chan"),
                    InlineKeyboardButton(
                        "🔓 إيقاف الاشتراك" if forced_on else "🔒 تفعيل الاشتراك",
                        callback_data="adm:toggle_sub",
                    ),
                ],
                [
                    InlineKeyboardButton("👥 آخر المستخدمين", callback_data="adm:users"),
                    InlineKeyboardButton("⬅️ قائمة البوت", callback_data="menu:home"),
                ],
            ]
        )
        return text, kb

    # --- Callback Query Dispatcher ---

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query:
            return
        data = query.data or ""
        if data == "noop":
            await query.answer()
            return

        # Handle forced subscription verification button
        if data == "sub:check":
            user_record = self._sync_user(update)
            if not user_record:
                await query.answer()
                return
            uid = int(user_record["user_id"])
            if not self.db.is_admin(uid) and self.db.is_forced_sub_enabled():
                is_sub, err = await self._is_user_subscribed(context, uid)
                if not is_sub:
                    alert = (
                        "⚠️ تعذر التحقق تلقائياً الآن، تأكد من اشتراكك في الصفحة ثم حاول مجدداً."
                        if err
                        else "❌ لم يتم العثور على اشتراكك في الصفحة بعد. اشترك أولاً ثم حاول مجدداً."
                    )
                    await query.answer(alert, show_alert=True)
                    return
            await query.answer("✅ تم التحقق من اشتراكك بنجاح!")
            text, kb = await self._render_main_menu(user_record)
            if query.message:
                await self._safe_edit(query.message, text, kb)
            return

        # Gate all other callbacks
        user_record = await self._ensure_access(update, context, from_callback=True)
        if not user_record:
            return
        uid = int(user_record["user_id"])

        # Admin callbacks
        if data.startswith("adm:"):
            if not self.db.is_admin(uid):
                await query.answer("⛔ للأدمن فقط.", show_alert=True)
                return
            await self._handle_admin_callback(query, context, uid, data)
            return

        # Main menu routes
        if data == "menu:home":
            self.db.clear_user_state(uid)
            await query.answer()
            text, kb = await self._render_main_menu(user_record)
            await self._safe_edit(query.message, text, kb)
            return

        if data.startswith("menu:voices:"):
            page = int(data.split(":")[-1])
            await query.answer()
            text, kb = await self._voices_view(user_record, page=page)
            await self._safe_edit(query.message, text, kb)
            return

        if data.startswith("v:ref:"):
            page = int(data.split(":")[-1])
            await query.answer("🔄 جاري تحديث الأصوات...")
            text, kb = await self._voices_view(user_record, page=page, force_refresh=True)
            await self._safe_edit(query.message, text, kb)
            return

        if data.startswith("v:s:") or data.startswith("v:i:"):
            voices = await asyncio.to_thread(self.elevenlabs.list_voices)
            selected: Optional[Dict[str, Any]] = None
            if data.startswith("v:s:"):
                vid = data[4:]
                selected = next((v for v in voices if v["voice_id"] == vid), None)
            else:
                idx = int(data[4:])
                if 0 <= idx < len(voices):
                    selected = voices[idx]
            if not selected:
                await query.answer("⚠️ الصوت غير موجود، حدّث القائمة.", show_alert=True)
                return
            self.db.set_user_voice(uid, selected["voice_id"], selected["name"])
            user_record = self.db.get_user(uid) or user_record
            await query.answer(f"✅ تم اختيار الصوت: {selected['name']}")
            text, kb = await self._render_main_menu(user_record)
            await self._safe_edit(query.message, text, kb)
            return

        if data.startswith("v:p:") or data.startswith("v:pi:"):
            voices = await asyncio.to_thread(self.elevenlabs.list_voices)
            selected = None
            if data.startswith("v:p:"):
                vid = data[4:]
                selected = next((v for v in voices if v["voice_id"] == vid), None)
            else:
                idx = int(data[5:])
                if 0 <= idx < len(voices):
                    selected = voices[idx]
            if not selected or not selected.get("preview_url"):
                await query.answer("⚠️ لا تتوفر معاينة لهذا الصوت.", show_alert=True)
                return
            await query.answer("🔊 جاري إرسال عينة الصوت...")
            try:
                await query.message.reply_audio(
                    audio=selected["preview_url"],
                    title=f"Preview - {selected['name']}",
                    performer="ElevenLabs",
                    caption=f"🔊 معاينة الصوت: <b>{html.escape(selected['name'])}</b>",
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError as exc:
                await query.message.reply_text(f"🔊 رابط المعاينة: {selected['preview_url']}\n({exc})")
            return

        if data == "menu:models" or data == "m:ref":
            force = data == "m:ref"
            await query.answer("🔄 جاري التحديث..." if force else None)
            text, kb = await self._models_view(user_record, force_refresh=force)
            await self._safe_edit(query.message, text, kb)
            return

        if data.startswith("m:i:"):
            idx = int(data[4:])
            models = await asyncio.to_thread(self.elevenlabs.list_models)
            if not (0 <= idx < len(models)):
                await query.answer("⚠️ الموديل غير متاح.", show_alert=True)
                return
            chosen = models[idx]
            self.db.set_user_model(uid, chosen["model_id"])
            user_record = self.db.get_user(uid) or user_record
            await query.answer(f"✅ تم اختيار الموديل: {chosen['name']}")
            text, kb = await self._models_view(user_record)
            await self._safe_edit(query.message, text, kb)
            return

        if data == "menu:settings":
            await query.answer()
            text, kb = self._settings_view(user_record)
            await self._safe_edit(query.message, text, kb)
            return

        if data.startswith("s:"):
            updated_user = self._apply_voice_setting_action(uid, user_record, data)
            await query.answer("✅ تم التحديث")
            text, kb = self._settings_view(updated_user)
            await self._safe_edit(query.message, text, kb)
            return

        if data == "menu:quota":
            await query.answer()
            text, kb = await self._quota_view()
            await self._safe_edit(query.message, text, kb)
            return

        if data == "menu:history":
            await query.answer()
            text, kb = self._history_view(user_record)
            await self._safe_edit(query.message, text, kb)
            return

        if data == "menu:help":
            await query.answer()
            text, kb = self._help_content()
            await self._safe_edit(query.message, text, kb)
            return

        await query.answer()

    def _apply_voice_setting_action(
        self, uid: int, user_record: Dict[str, Any], data: str
    ) -> Dict[str, Any]:
        if data == "s:boost":
            new_val = not bool(user_record.get("use_speaker_boost", 1))
            return self.db.update_voice_settings(uid, use_speaker_boost=new_val) or user_record
        if data == "s:reset":
            return self.db.reset_voice_settings(uid) or user_record
        if data == "s:pre:bal":
            return (
                self.db.update_voice_settings(
                    uid, stability=0.5, similarity_boost=0.75, style=0.0, use_speaker_boost=True
                )
                or user_record
            )
        if data == "s:pre:exp":
            return (
                self.db.update_voice_settings(
                    uid, stability=0.35, similarity_boost=0.80, style=0.45, use_speaker_boost=True
                )
                or user_record
            )
        if data == "s:pre:stb":
            return (
                self.db.update_voice_settings(
                    uid, stability=0.80, similarity_boost=0.75, style=0.0, use_speaker_boost=True
                )
                or user_record
            )
        if data.startswith("s:adj:"):
            _, _, field, delta_str = data.split(":", 3)
            delta = float(delta_str)
            current = float(user_record.get(field, 0.5))
            if field in ("stability", "similarity_boost", "style"):
                return self.db.update_voice_settings(uid, **{field: current + delta}) or user_record
        return user_record

    # --- Admin Callbacks & Flows ---

    async def _handle_admin_callback(
        self,
        query: Any,
        context: ContextTypes.DEFAULT_TYPE,
        uid: int,
        data: str,
    ) -> None:
        if data == "adm:home":
            self.db.clear_user_state(uid)
            await query.answer()
            text, kb = self._admin_home_view()
            await self._safe_edit(query.message, text, kb)
            return

        if data == "adm:toggle_sub":
            new_state = not self.db.is_forced_sub_enabled()
            self.db.set_forced_sub_enabled(new_state)
            await query.answer(
                f"{'🔒 تم تفعيل الاشتراك الإجباري' if new_state else '🔓 تم إيقاف الاشتراك الإجباري'}"
            )
            text, kb = self._admin_home_view()
            await self._safe_edit(query.message, text, kb)
            return

        if data == "adm:el":
            await query.answer("🩺 جاري فحص ElevenLabs...")
            health = await asyncio.to_thread(self.elevenlabs.health_check)
            if health["ok"]:
                limit = health.get("character_limit") or 0
                used = health.get("character_count") or 0
                rem = health.get("remaining") or 0
                quota_info = (
                    f"• الاستهلاك: <code>{used:,}</code> / <code>{limit:,}</code> (المتبقي: <code>{rem:,}</code>)\n"
                    if limit
                    else ""
                )
                extra = f"\nℹ️ {html.escape(health['error'])}" if health.get("error") else ""
                text = (
                    "🩺 <b>نتيجة فحص ElevenLabs API</b>\n\n"
                    f"• الحالة: <b>سليم ✅</b> ({health['latency_ms']} ms)\n"
                    f"• الخطة: <code>{html.escape(str(health['tier']))}</code> ({html.escape(str(health['status']))})\n"
                    f"{quota_info}{extra}"
                )
            else:
                text = (
                    "🩺 <b>نتيجة فحص ElevenLabs API</b>\n\n"
                    f"• الحالة: <b>فشل ❌</b> ({health['latency_ms']} ms)\n"
                    f"• السبب: <code>{html.escape(str(health['error']))}</code>"
                )
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ لوحة الأدمن", callback_data="adm:home")]])
            await self._safe_edit(query.message, text, kb)
            return

        if data == "adm:users":
            await query.answer()
            users = self.db.get_recent_users(12)
            lines = ["👥 <b>آخر المستخدمين النشطين</b>", ""]
            for u in users:
                ban_tag = " 🚫" if u["is_banned"] else ""
                uname = f"@{u['username']}" if u["username"] else u["first_name"] or "NoName"
                lines.append(
                    f"• <code>{u['user_id']}</code> | {html.escape(uname)}{ban_tag} | "
                    f"{u['total_conversions']} تحويل ({u['total_characters']:,} حرف)"
                )
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ لوحة الأدمن", callback_data="adm:home")]])
            await self._safe_edit(query.message, "\n".join(lines), kb)
            return

        if data == "adm:bcast":
            self.db.set_user_state(uid, "adm_bcast_wait")
            await query.answer()
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ إلغاء", callback_data="adm:home")]])
            await self._safe_edit(
                query.message,
                "📢 <b>بث رسالة جماعية</b>\n\nأرسل الآن نص الرسالة التي تريد إرسالها لجميع المستخدمين:",
                kb,
            )
            return

        if data == "adm:bcast_send":
            state_data = self.db.get_user_state(uid)
            if not state_data or state_data[0] != "adm_bcast_confirm":
                await query.answer("⚠️ انتهت صلاحية المسودة.", show_alert=True)
                return
            msg_text = state_data[1].get("text", "")
            self.db.clear_user_state(uid)
            await query.answer("🚀 بدأ إرسال البث...")
            await self._safe_edit(query.message, "🚀 <b>جاري بث الرسالة...</b>")
            sent, failed, total = await self._execute_broadcast(context, msg_text)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ لوحة الأدمن", callback_data="adm:home")]])
            await self._safe_edit(
                query.message,
                f"✅ <b>اكتمل البث الجماعي</b>\n\n"
                f"• إجمالي المستهدفين: <code>{total}</code>\n"
                f"• تم الإرسال بنجاح: <code>{sent}</code>\n"
                f"• فشل / حظر البوت: <code>{failed}</code>",
                kb,
            )
            return

        if data == "adm:ban":
            self.db.set_user_state(uid, "adm_ban_wait")
            await query.answer()
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ إلغاء", callback_data="adm:home")]])
            await self._safe_edit(
                query.message,
                "🚫 <b>إدارة الحظر</b>\n\nأرسل معرّف المستخدم الرقمي (مثال: <code>123456789</code>) أو اسمه (مثال: <code>@username</code>):",
                kb,
            )
            return

        if data.startswith("adm:doban:") or data.startswith("adm:dounban:"):
            ban_flag = data.startswith("adm:doban:")
            target_id = int(data.split(":")[-1])
            if ban_flag and self.db.is_admin(target_id):
                await query.answer("⚠️ لا يمكن حظر حساب أدمن.", show_alert=True)
                return
            self.db.set_user_banned(target_id, ban_flag)
            await query.answer("✅ تم تحديث حالة المستخدم")
            text, kb = self._admin_home_view()
            await self._safe_edit(query.message, text, kb)
            return

        if data == "adm:chan":
            self.db.set_user_state(uid, "adm_chan_wait")
            await query.answer()
            _, url, label = self.db.get_required_channel_info()
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ إلغاء", callback_data="adm:home")]])
            await self._safe_edit(
                query.message,
                f"📣 <b>تحديث قناة الاشتراك الإجباري</b>\n\n"
                f"القناة الحالية: <code>{html.escape(label)}</code> ({html.escape(url)})\n\n"
                f"أرسل الآن اسم القناة الجديد (مثال: <code>@txttospeechali</code> أو رابط <code>https://t.me/...</code>).\n"
                f"<i>تذكّر: يجب أن يكون البوت مشرفاً (Admin) في القناة للتحقق من الاشتراك.</i>",
                kb,
                disable_web_page_preview=True,
            )
            return

    def _resolve_or_create_target_user(self, identifier: str) -> Optional[Dict[str, Any]]:
        found = self.db.find_user_by_identifier(identifier)
        if found:
            return found
        cleaned = (identifier or "").strip()
        if cleaned.lstrip("-").isdigit():
            return self.db.upsert_user(user_id=int(cleaned))
        return None

    async def _prompt_broadcast_confirm(
        self, message: Any, admin_id: int, text: str
    ) -> None:
        targets = self.db.get_all_user_ids(exclude_banned=True)
        self.db.set_user_state(admin_id, "adm_bcast_confirm", {"text": text})
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"✅ تأكيد الإرسال ({len(targets)})", callback_data="adm:bcast_send"
                    ),
                    InlineKeyboardButton("❌ إلغاء", callback_data="adm:home"),
                ]
            ]
        )
        await message.reply_text(
            f"📢 <b>معاينة البث الجماعي</b>\n"
            f"المستهدفون: <code>{len(targets)}</code> مستخدم غير محظور\n\n"
            f"<blockquote>{html.escape(text[:1000])}</blockquote>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )

    async def _execute_broadcast(
        self, context: ContextTypes.DEFAULT_TYPE, msg_text: str
    ) -> Tuple[int, int, int]:
        targets = self.db.get_all_user_ids(exclude_banned=True)
        sent = 0
        failed = 0
        for tid in targets:
            try:
                await context.bot.send_message(chat_id=tid, text=msg_text)
                sent += 1
            except RetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after) + 0.5)
                try:
                    await context.bot.send_message(chat_id=tid, text=msg_text)
                    sent += 1
                except TelegramError:
                    failed += 1
            except (Forbidden, BadRequest, TelegramError):
                failed += 1
            await asyncio.sleep(0.04)
        return sent, failed, len(targets)

    # --- Text Message Handling ---

    async def on_text_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_user:
            return
        text = (update.effective_message.text or "").strip()
        if not text:
            return

        uid = update.effective_user.id
        # Handle pending admin multi-step state before TTS
        if self.db.is_admin(uid):
            state_data = self.db.get_user_state(uid)
            if state_data:
                handled = await self._handle_admin_text_state(
                    update.effective_message, uid, state_data[0], text
                )
                if handled:
                    return

        user_record = await self._ensure_access(update, context)
        if not user_record:
            return

        await self._process_tts(update, context, user_record, text)

    async def on_non_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_record = await self._ensure_access(update, context)
        if not user_record or not update.effective_message:
            return
        await update.effective_message.reply_text(
            "✍️ يرجى إرسال نص مكتوب فقط ليتم تحويله إلى صوت."
        )

    async def _handle_admin_text_state(
        self, message: Any, uid: int, state: str, text: str
    ) -> bool:
        if state == "adm_bcast_wait":
            await self._prompt_broadcast_confirm(message, uid, text)
            return True

        if state == "adm_ban_wait":
            self.db.clear_user_state(uid)
            target = self._resolve_or_create_target_user(text)
            if not target:
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ لوحة الأدمن", callback_data="adm:home")]])
                await message.reply_text("❌ لم يتم العثور على هذا المستخدم.", reply_markup=kb)
                return True
            tid = int(target["user_id"])
            is_banned = bool(target.get("is_banned"))
            uname = f"@{target['username']}" if target.get("username") else target.get("first_name") or "-"
            btn = (
                InlineKeyboardButton("✅ فك الحظر", callback_data=f"adm:dounban:{tid}")
                if is_banned
                else InlineKeyboardButton("🚫 حظر المستخدم", callback_data=f"adm:doban:{tid}")
            )
            kb = InlineKeyboardMarkup([[btn], [InlineKeyboardButton("⬅️ لوحة الأدمن", callback_data="adm:home")]])
            await message.reply_text(
                f"👤 <b>بيانات المستخدم</b>\n\n"
                f"• ID: <code>{tid}</code>\n"
                f"• الاسم: {html.escape(uname)}\n"
                f"• الحالة: <b>{'محظور 🚫' if is_banned else 'نشط ✅'}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return True

        if state == "adm_chan_wait":
            self.db.clear_user_state(uid)
            chat_id, url = self.db.set_required_channel(text)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ لوحة الأدمن", callback_data="adm:home")]])
            await message.reply_text(
                f"✅ تم تحديث القناة المطلوبة إلى:\n<code>{html.escape(str(chat_id))}</code>\n{html.escape(url)}",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return True

        return False

    # --- TTS Conversion Pipeline ---

    async def _process_tts(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        user_record: Dict[str, Any],
        text: str,
    ) -> None:
        message = update.effective_message
        if not message:
            return
        uid = int(user_record["user_id"])

        if len(text) > self.config.max_text_length:
            await message.reply_text(
                f"⚠️ النص طويل جداً ({len(text):,} حرف).\n"
                f"الحد الأقصى المسموح به في الرسالة الواحدة هو <code>{self.config.max_text_length:,}</code> حرف.",
                parse_mode=ParseMode.HTML,
            )
            return

        voice_id, voice_name = await self._resolve_user_voice(user_record)
        model_id = user_record.get("selected_model_id") or self.config.default_model_id

        # Respect model's maximum request length while chunking safely
        model_info = await asyncio.to_thread(self.elevenlabs.get_model_info, model_id)
        model_limit = int((model_info or {}).get("maximum_text_length_per_request") or 2500)
        safe_chunk_size = min(self.config.tts_chunk_size, model_limit)

        chunks = chunk_text(text, max_chars=safe_chunk_size)
        if not chunks:
            await message.reply_text("⚠️ يرجى إرسال نص صالح للتحويل.")
            return

        status_msg = await message.reply_text(
            f"⏳ جاري تحويل النص إلى صوت... ({len(chunks)} جزء)" if len(chunks) > 1 else "⏳ جاري تحويل النص إلى صوت..."
        )

        total_chars_used = 0
        try:
            for idx, chunk in enumerate(chunks, start=1):
                await context.bot.send_chat_action(chat_id=message.chat_id, action=ChatAction.UPLOAD_VOICE)
                audio_bytes, chars_used = await asyncio.to_thread(
                    self.elevenlabs.text_to_speech,
                    text=chunk,
                    voice_id=voice_id,
                    model_id=model_id,
                    stability=float(user_record.get("stability", 0.5)),
                    similarity_boost=float(user_record.get("similarity_boost", 0.75)),
                    style=float(user_record.get("style", 0.0)),
                    use_speaker_boost=bool(user_record.get("use_speaker_boost", 1)),
                )
                total_chars_used += chars_used

                bio = io.BytesIO(audio_bytes)
                bio.name = f"ali_tts_{idx}.mp3"
                part_label = f" ({idx}/{len(chunks)})" if len(chunks) > 1 else ""
                caption = (
                    f"🎙️ <b>{html.escape(voice_name)}</b>{part_label}\n"
                    f"🧠 <code>{html.escape(model_id)}</code> | 🔤 {chars_used:,} حرف"
                )
                await message.reply_audio(
                    audio=bio,
                    title=f"TTS{part_label}",
                    performer=voice_name,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                )

            self.db.record_conversion(
                user_id=uid,
                voice_id=voice_id,
                voice_name=voice_name,
                model_id=model_id,
                text_preview=text,
                char_count=total_chars_used or len(text),
                chunks_count=len(chunks),
                status="success",
            )
            try:
                await status_msg.delete()
            except TelegramError:
                pass

        except ElevenLabsError as exc:
            logger.error("ElevenLabs TTS failed for user=%s: %s", uid, exc.message)
            self.db.record_conversion(
                user_id=uid,
                voice_id=voice_id,
                voice_name=voice_name,
                model_id=model_id,
                text_preview=text,
                char_count=len(text),
                chunks_count=len(chunks),
                status="error",
                error_message=exc.message,
            )
            err_msg = (
                f"❌ تعذر تحويل النص إلى صوت.\n"
                f"السبب: <code>{html.escape(exc.message)}</code>"
            )
            if exc.code == "quota_exceeded" or exc.status_code == 402:
                err_msg = "❌ تم استهلاك رصيد الأحرف في حساب ElevenLabs حالياً."
            try:
                await status_msg.edit_text(err_msg, parse_mode=ParseMode.HTML)
            except TelegramError:
                await message.reply_text(err_msg, parse_mode=ParseMode.HTML)
        except Exception as exc:
            logger.exception("Unexpected error during TTS for user=%s", uid)
            self.db.record_conversion(
                user_id=uid,
                voice_id=voice_id,
                voice_name=voice_name,
                model_id=model_id,
                text_preview=text,
                char_count=len(text),
                chunks_count=len(chunks),
                status="error",
                error_message=str(exc),
            )
            try:
                await status_msg.edit_text("❌ حدث خطأ غير متوقع أثناء التحويل، حاول مرة أخرى.")
            except TelegramError:
                pass

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.error("Unhandled Telegram update error: %s", context.error, exc_info=context.error)
