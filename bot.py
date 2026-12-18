import os
import io
import asyncio
import sqlite3
import discord
import imagehash

from datetime import datetime, timezone
from PIL import Image
from dotenv import load_dotenv
from discord import app_commands
from discord.ext import commands

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID", "0"))

# =====================================
# الإعدادات
# =====================================

COMMAND_CHANNEL_ID = 1576511144695431178
REVIEW_CHANNEL_ID = 1583133689544573090
PROMOTION_CHANNEL_ID = 1575282133310767275

ADMIN_ROLE_ID = 1475642432413761791
ROLE_MANAGER_ID = 1475642432413761791
REVIEWER_ROLE_IDS = [1475237583582793780]

DB = "achievements.sqlite3"

if not TOKEN:
    raise RuntimeError("لم يتم العثور على DISCORD_TOKEN")


# =====================================
# قاعدة البيانات
# =====================================

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row

conn.execute("""
CREATE TABLE IF NOT EXISTS achievements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    description TEXT NOT NULL,
    image_url TEXT NOT NULL,
    image_hash TEXT NOT NULL,
    points INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    reviewer_id INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
""")

conn.execute("""
CREATE TABLE IF NOT EXISTS promotions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    reviewer_id INTEGER NOT NULL,
    old_role TEXT,
    new_role TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
""")

conn.execute("""
CREATE TABLE IF NOT EXISTS attendance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT,
    duration INTEGER DEFAULT 0
)
""")

conn.execute("""
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    request_type TEXT NOT NULL,
    reason TEXT NOT NULL,
    start_date TEXT,
    end_date TEXT,
    status TEXT DEFAULT 'pending',
    reviewer_id INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    admin_name TEXT,
    leave_duration TEXT
)
""")

request_columns = {
    row["name"]
    for row in conn.execute("PRAGMA table_info(requests)").fetchall()
}

if "admin_name" not in request_columns:
    conn.execute("ALTER TABLE requests ADD COLUMN admin_name TEXT")

if "leave_duration" not in request_columns:
    conn.execute("ALTER TABLE requests ADD COLUMN leave_duration TEXT")

conn.execute("""
CREATE TABLE IF NOT EXISTS admin_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER NOT NULL,
    reviewer_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
""")

conn.execute("""
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER NOT NULL,
    sender_id INTEGER NOT NULL,
    message TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
""")

conn.execute("""
CREATE TABLE IF NOT EXISTS bot_settings (
    setting_key TEXT PRIMARY KEY,
    setting_value TEXT
)
""")

conn.commit()


# =====================================
# الدوال المساعدة
# =====================================

def has_role(member, role_ids):
    return isinstance(member, discord.Member) and any(
        role.id in role_ids for role in member.roles
    )


def is_admin(member):
    return has_role(member, [ADMIN_ROLE_ID])


def is_reviewer(member):
    return has_role(member, REVIEWER_ROLE_IDS)


def is_staff(member):
    return is_admin(member) or is_reviewer(member)


def get_points(user_id):
    result = conn.execute("""
        SELECT COALESCE(SUM(points), 0)
        FROM achievements
        WHERE user_id = ? AND status = 'accepted'
    """, (user_id,)).fetchone()

    return result[0]


def get_achievements_count(user_id):
    result = conn.execute("""
        SELECT COUNT(*)
        FROM achievements
        WHERE user_id = ? AND status = 'accepted'
    """, (user_id,)).fetchone()

    return result[0]


def current_time():
    return datetime.now(timezone.utc)


def timestamp_text(value):
    try:
        dt = datetime.fromisoformat(value)

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        return f"<t:{int(dt.timestamp())}:F>"

    except (ValueError, TypeError):
        return str(value)


def add_admin_log(target_id, reviewer_id, action, reason):
    conn.execute("""
        INSERT INTO admin_logs
        (target_id, reviewer_id, action, reason)
        VALUES (?, ?, ?, ?)
    """, (target_id, reviewer_id, action, reason))

    conn.commit()


async def get_channel(channel_id):
    channel = bot.get_channel(channel_id)

    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except discord.HTTPException:
            return None

    return channel


async def send_dm(user, message):
    try:
        await user.send(message)
    except (discord.Forbidden, discord.HTTPException):
        pass


# =====================================
# حالات رفع الإنجازات
# =====================================

pending_uploads = {}
achievement_message_lock = asyncio.Lock()


# =====================================
# إنشاء البوت
# =====================================

intents = discord.Intents.default()
intents.members = True
intents.message_content = True


class AchievementBot(commands.Bot):

    async def setup_hook(self):

        achievement_rows = conn.execute("""
            SELECT id FROM achievements
            WHERE status = 'pending'
        """).fetchall()

        for row in achievement_rows:
            self.add_view(ReviewView(row["id"]))

        request_rows = conn.execute("""
            SELECT id FROM requests
            WHERE status = 'pending'
        """).fetchall()

        for row in request_rows:
            self.add_view(RequestReviewView(row["id"]))

        self.add_view(AchievementSubmitView())

        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

        print("تمت مزامنة أوامر البوت.")


bot = AchievementBot(
    command_prefix="!",
    intents=intents
)


# =====================================
# نماذج تقديم الطلبات
# =====================================

class RequestModal(discord.ui.Modal):

    def __init__(self, request_type):

        self.request_type = request_type

        if request_type == "leave":
            super().__init__(title="🌴 تقديم طلب إجازة")

            self.admin_name = discord.ui.TextInput(
                label="اسم الإداري",
                placeholder="اكتب اسمك الإداري",
                min_length=2,
                max_length=100,
                required=True
            )

            self.leave_duration = discord.ui.TextInput(
                label="مدة الإجازة",
                placeholder="مثال: 5 أيام أو أسبوع",
                min_length=1,
                max_length=100,
                required=True
            )

            self.reason = discord.ui.TextInput(
                label="سبب الإجازة",
                placeholder="اكتب سبب طلب الإجازة...",
                style=discord.TextStyle.paragraph,
                min_length=3,
                max_length=1000,
                required=True
            )

            self.add_item(self.admin_name)
            self.add_item(self.leave_duration)
            self.add_item(self.reason)

        else:
            super().__init__(title="📋 تقديم طلب استقالة")

            self.admin_name = discord.ui.TextInput(
                label="اسم الإداري",
                placeholder="اكتب اسمك الإداري",
                min_length=2,
                max_length=100,
                required=True
            )

            self.reason = discord.ui.TextInput(
                label="سبب الاستقالة",
                placeholder="اكتب سبب طلب الاستقالة...",
                style=discord.TextStyle.paragraph,
                min_length=3,
                max_length=1000,
                required=True
            )

            self.add_item(self.admin_name)
            self.add_item(self.reason)

    async def on_submit(self, interaction):

        admin_name = self.admin_name.value.strip()
        reason = self.reason.value.strip()

        leave_duration = (
            self.leave_duration.value.strip()
            if self.request_type == "leave"
            else None
        )

        if len(admin_name) < 2:
            return await interaction.response.send_message(
                "يرجى كتابة اسم الإداري بشكل صحيح.",
                ephemeral=True
            )

        if len(reason) < 3:
            return await interaction.response.send_message(
                "يرجى كتابة سبب الطلب بشكل صحيح.",
                ephemeral=True
            )

        if self.request_type == "leave" and not leave_duration:
            return await interaction.response.send_message(
                "يرجى كتابة مدة الإجازة.",
                ephemeral=True
            )

        cursor = conn.execute("""
            INSERT INTO requests
            (
                user_id,
                request_type,
                reason,
                admin_name,
                leave_duration
            )
            VALUES (?, ?, ?, ?, ?)
        """, (
            interaction.user.id,
            self.request_type,
            reason,
            admin_name,
            leave_duration
        ))

        conn.commit()

        request_id = cursor.lastrowid
        is_leave = self.request_type == "leave"

        embed = discord.Embed(
            title=(
                "🌴 طلب إجازة جديد"
                if is_leave
                else "📋 طلب استقالة جديد"
            ),
            description="يوجد طلب إداري جديد بانتظار المراجعة.",
            color=discord.Color.gold(),
            timestamp=current_time()
        )

        embed.add_field(
            name="اسم الإداري",
            value=admin_name,
            inline=True
        )

        embed.add_field(
            name="مقدم الطلب",
            value=interaction.user.mention,
            inline=True
        )

        if is_leave:
            embed.add_field(
                name="مدة الإجازة",
                value=leave_duration,
                inline=False
            )

            embed.add_field(
                name="سبب الإجازة",
                value=reason,
                inline=False
            )
        else:
            embed.add_field(
                name="سبب الاستقالة",
                value=reason,
                inline=False
            )

        embed.add_field(
            name="رقم الطلب",
            value=f"`#{request_id}`",
            inline=True
        )

        embed.add_field(
            name="الحالة",
            value="🟡 قيد المراجعة",
            inline=True
        )

        embed.set_footer(text="منتدى الصحاري | SF")

        channel = await get_channel(REVIEW_CHANNEL_ID)

        if not channel:
            return await interaction.response.send_message(
                "تعذر الوصول إلى روم مراجعة الطلبات. تم حفظ طلبك، يرجى إبلاغ الإدارة.",
                ephemeral=True
            )

        try:
            await channel.send(
                content=" ".join(
                    f"<@&{role_id}>"
                    for role_id in REVIEWER_ROLE_IDS
                ),
                embed=embed,
                view=RequestReviewView(request_id),
                allowed_mentions=discord.AllowedMentions(roles=True)
            )

        except discord.HTTPException:
            return await interaction.response.send_message(
                "تعذر إرسال الطلب للمراجعة. تم حفظ بيانات الطلب، يرجى إبلاغ الإدارة.",
                ephemeral=True
            )

        await interaction.response.send_message(
            (
                "✅ تم إرسال طلب الإجازة بنجاح.\nسيتم إشعارك عند صدور قرار المراجعة."
                if is_leave
                else
                "✅ تم إرسال طلب الاستقالة بنجاح.\nسيتم إشعارك عند صدور قرار المراجعة."
            ),
            ephemeral=True
        )


# =====================================
# أزرار تقديم الطلبات والإنجازات
# =====================================

class AchievementSubmitView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="تقديم إنجاز",
        style=discord.ButtonStyle.primary,
        emoji="🏆",
        custom_id="achievement_submit_button",
        row=0
    )
    async def submit(self, interaction, button):

        if not is_admin(interaction.user):
            return await interaction.response.send_message(
                "هذا الزر مخصص للإدارة فقط.",
                ephemeral=True
            )

        if interaction.channel_id != COMMAND_CHANNEL_ID:
            return await interaction.response.send_message(
                "استخدم الزر في روم تقديم الطلبات المخصص.",
                ephemeral=True
            )

        await interaction.response.send_modal(
            AchievementDescriptionModal()
        )

    @discord.ui.button(
        label="تقديم طلب إجازة",
        style=discord.ButtonStyle.success,
        emoji="🌴",
        custom_id="leave_request_button",
        row=1
    )
    async def leave_button(self, interaction, button):

        if not is_admin(interaction.user):
            return await interaction.response.send_message(
                "هذا الزر مخصص للإدارة فقط.",
                ephemeral=True
            )

        if interaction.channel_id != COMMAND_CHANNEL_ID:
            return await interaction.response.send_message(
                "استخدم الزر في روم تقديم الطلبات المخصص.",
                ephemeral=True
            )

        await interaction.response.send_modal(RequestModal("leave"))

    @discord.ui.button(
        label="تقديم طلب استقالة",
        style=discord.ButtonStyle.danger,
        emoji="📋",
        custom_id="resignation_request_button",
        row=1
    )
    async def resignation_button(self, interaction, button):

        if not is_admin(interaction.user):
            return await interaction.response.send_message(
                "هذا الزر مخصص للإدارة فقط.",
                ephemeral=True
            )

        if interaction.channel_id != COMMAND_CHANNEL_ID:
            return await interaction.response.send_message(
                "استخدم الزر في روم تقديم الطلبات المخصص.",
                ephemeral=True
            )

        await interaction.response.send_modal(
            RequestModal("resignation")
        )


# =====================================
# نموذج شرح الإنجاز
# =====================================

class AchievementDescriptionModal(discord.ui.Modal):

    def __init__(self):
        super().__init__(title="تقديم إنجاز جديد")

        self.description = discord.ui.TextInput(
            label="شرح الإنجاز",
            placeholder="اكتب شرح الإنجاز الذي قمت به...",
            style=discord.TextStyle.paragraph,
            min_length=3,
            max_length=1000,
            required=True
        )

        self.add_item(self.description)

    async def on_submit(self, interaction):

        if not is_admin(interaction.user):
            return await interaction.response.send_message(
                "هذا النموذج مخصص للإدارة فقط.",
                ephemeral=True
            )

        if interaction.channel_id != COMMAND_CHANNEL_ID:
            return await interaction.response.send_message(
                "استخدم زر التقديم في روم الإنجازات.",
                ephemeral=True
            )

        pending_uploads[interaction.user.id] = {
            "description": self.description.value,
            "created_at": current_time()
        }

        await interaction.response.send_message(
            "تم استلام وصف الإنجاز.\n"
            "أرسل صورة الإنجاز الآن برسالة منفصلة في هذا الروم.\n"
            "لديك 10 دقائق لإرسال الصورة.",
            ephemeral=True
        )


# =====================================
# رسالة تقديم الطلبات
# =====================================

def submission_embed():

    return discord.Embed(
        title="📋 تقديم الطلبات | SF",
        description=(
            "مرحباً بك في نظام تقديم الطلبات الإدارية.\n\n"
            "اختر نوع الطلب المناسب من الأزرار الموجودة بالأسفل:\n\n"
            "🏆 **تقديم إنجاز**\n"
            "لتسجيل إنجازاتك وإرسالها للمراجعة.\n\n"
            "🌴 **تقديم طلب إجازة**\n"
            "لتقديم طلب إجازة مع تحديد مدتها وسببها.\n\n"
            "📋 **تقديم طلب استقالة**\n"
            "لتقديم طلب استقالة مع توضيح السبب.\n\n"
            "سيتم إرسال الطلبات إلى الإدارة المختصة للمراجعة."
        ),
        color=discord.Color.blue()
    )


async def setup_achievement_message():

    async with achievement_message_lock:

        channel = await get_channel(COMMAND_CHANNEL_ID)

        if not channel:
            print("تعذر العثور على روم تقديم الطلبات.")
            return

        saved_id = conn.execute("""
            SELECT setting_value
            FROM bot_settings
            WHERE setting_key = 'achievement_submit_message'
        """).fetchone()

        if saved_id:

            try:
                message_id = int(saved_id["setting_value"])
                message = await channel.fetch_message(message_id)

                await message.edit(
                    embed=submission_embed(),
                    view=AchievementSubmitView()
                )

                print("تم تحديث رسالة تقديم الطلبات.")
                return

            except discord.NotFound:
                print("رسالة تقديم الطلبات محذوفة، سيتم إنشاء رسالة جديدة.")

            except (discord.HTTPException, ValueError, TypeError):
                print("تعذر الوصول إلى الرسالة القديمة.")

        try:
            message = await channel.send(
                embed=submission_embed(),
                view=AchievementSubmitView()
            )

            conn.execute("""
                INSERT OR REPLACE INTO bot_settings
                (setting_key, setting_value)
                VALUES ('achievement_submit_message', ?)
            """, (str(message.id),))

            conn.commit()

            print(f"تم إنشاء رسالة تقديم الطلبات بنجاح. الرقم: {message.id}")

        except discord.HTTPException as error:
            print(f"تعذر إنشاء رسالة تقديم الطلبات: {error}")


# =====================================
# مراقبة حذف رسالة تقديم الطلبات
# =====================================

@bot.event
async def on_raw_message_delete(payload):

    if payload.channel_id != COMMAND_CHANNEL_ID:
        return

    async with achievement_message_lock:

        saved = conn.execute("""
            SELECT setting_value
            FROM bot_settings
            WHERE setting_key = 'achievement_submit_message'
        """).fetchone()

        if not saved:
            return

        try:
            saved_message_id = int(saved["setting_value"])
        except (ValueError, TypeError):
            return

        if payload.message_id != saved_message_id:
            return

        print("تم حذف رسالة تقديم الطلبات.")

        await asyncio.sleep(2)

        channel = await get_channel(COMMAND_CHANNEL_ID)

        if not channel:
            print("تعذر العثور على روم تقديم الطلبات.")
            return

        try:
            new_message = await channel.send(
                embed=submission_embed(),
                view=AchievementSubmitView()
            )

            conn.execute("""
                INSERT OR REPLACE INTO bot_settings
                (setting_key, setting_value)
                VALUES ('achievement_submit_message', ?)
            """, (str(new_message.id),))

            conn.commit()

            print(f"تم استرجاع رسالة تقديم الطلبات. الرقم الجديد: {new_message.id}")

        except discord.HTTPException as error:
            print(f"فشل استرجاع رسالة تقديم الطلبات: {error}")


# =====================================
# استقبال صور الإنجازات
# =====================================

@bot.event
async def on_message(message):

    if message.author.bot:
        return

    if message.channel.id == COMMAND_CHANNEL_ID:

        user_id = message.author.id

        if user_id in pending_uploads:

            data = pending_uploads[user_id]

            elapsed = (
                current_time() - data["created_at"]
            ).total_seconds()

            if elapsed > 600:
                pending_uploads.pop(user_id, None)

                await message.reply(
                    "انتهت مهلة تقديم الإنجاز. اضغط الزر وابدأ من جديد."
                )
                return

            if not message.attachments:
                return await message.reply(
                    "أرسل صورة الإنجاز كمرفق في رسالتك."
                )

            attachment = message.attachments[0]

            if (
                not attachment.content_type
                or not attachment.content_type.startswith("image/")
            ):
                return await message.reply("المرفق يجب أن يكون صورة.")

            try:
                image_data = await attachment.read()

                image = Image.open(io.BytesIO(image_data))
                image.verify()

                image = Image.open(io.BytesIO(image_data))
                image_hash = str(imagehash.phash(image))

            except Exception:
                return await message.reply(
                    "تعذر قراءة الصورة. أرسل صورة صحيحة."
                )

            duplicate = conn.execute("""
                SELECT id FROM achievements
                WHERE image_hash = ?
            """, (image_hash,)).fetchone()

            if duplicate:
                return await message.reply(
                    "هذه الصورة سبق استخدامها في إنجاز آخر.\nأرسل صورة مختلفة."
                )

            cursor = conn.execute("""
                INSERT INTO achievements
                (user_id, description, image_url, image_hash, status)
                VALUES (?, ?, ?, ?, 'pending')
            """, (
                user_id,
                data["description"],
                attachment.url,
                image_hash
            ))

            conn.commit()

            achievement_id = cursor.lastrowid
            pending_uploads.pop(user_id, None)

            embed = discord.Embed(
                title="طلب إنجاز جديد",
                color=discord.Color.gold()
            )

            embed.add_field(
                name="الإداري",
                value=message.author.mention,
                inline=False
            )

            embed.add_field(
                name="وصف الإنجاز",
                value=data["description"],
                inline=False
            )

            embed.add_field(
                name="رقم الطلب",
                value=str(achievement_id),
                inline=True
            )

            embed.add_field(
                name="الحالة",
                value="قيد المراجعة",
                inline=True
            )

            embed.set_image(url=attachment.url)

            review_channel = await get_channel(REVIEW_CHANNEL_ID)

            if review_channel:

                await review_channel.send(
                    content=" ".join(
                        f"<@&{role_id}>"
                        for role_id in REVIEWER_ROLE_IDS
                    ),
                    embed=embed,
                    view=ReviewView(achievement_id),
                    allowed_mentions=discord.AllowedMentions(roles=True)
                )

                await message.reply("تم إرسال إنجازك للمراجعة بنجاح.")

            else:
                await message.reply(
                    "تم حفظ الإنجاز، لكن تعذر الوصول إلى روم المراجعة. يرجى إبلاغ الإدارة."
                )

    await bot.process_commands(message)


# =====================================
# مراجعة الإنجازات
# =====================================

class PointsModal(discord.ui.Modal):

    def __init__(self, achievement_id):
        super().__init__(title="قبول الإنجاز")

        self.achievement_id = achievement_id

        self.points = discord.ui.TextInput(
            label="عدد النقاط",
            placeholder="اكتب عدد النقاط",
            min_length=1,
            max_length=6,
            required=True
        )

        self.add_item(self.points)

    async def on_submit(self, interaction):

        if not is_reviewer(interaction.user):
            return await interaction.response.send_message(
                "ما عندك صلاحية مراجعة الإنجازات.",
                ephemeral=True
            )

        try:
            points = int(self.points.value)

            if points < 1 or points > 100000:
                raise ValueError

        except ValueError:
            return await interaction.response.send_message(
                "اكتب عدد نقاط صحيح من 1 إلى 100000.",
                ephemeral=True
            )

        result = conn.execute("""
            SELECT user_id, status
            FROM achievements
            WHERE id = ?
        """, (self.achievement_id,)).fetchone()

        if not result or result["status"] != "pending":
            return await interaction.response.send_message(
                "تمت مراجعة هذا الطلب مسبقًا.",
                ephemeral=True
            )

        conn.execute("""
            UPDATE achievements
            SET status = 'accepted',
                points = ?,
                reviewer_id = ?
            WHERE id = ? AND status = 'pending'
        """, (
            points,
            interaction.user.id,
            self.achievement_id
        ))

        conn.commit()

        embed = interaction.message.embeds[0]
        embed.color = discord.Color.green()

        embed.add_field(
            name="حالة الطلب",
            value="تم قبول الإنجاز",
            inline=False
        )

        embed.add_field(
            name="النقاط المضافة",
            value=str(points),
            inline=True
        )

        embed.add_field(
            name="تمت المراجعة بواسطة",
            value=interaction.user.mention,
            inline=True
        )

        await interaction.response.edit_message(
            embed=embed,
            view=None
        )

        member = interaction.guild.get_member(result["user_id"])

        if member:
            await send_dm(
                member,
                f"تم قبول إنجازك!\nالنقاط المضافة: **{points}**"
            )


class ReviewView(discord.ui.View):

    def __init__(self, achievement_id):
        super().__init__(timeout=None)

        self.achievement_id = achievement_id

        self.accept.custom_id = f"achievement_accept:{achievement_id}"
        self.reject.custom_id = f"achievement_reject:{achievement_id}"

    @discord.ui.button(
        label="قبول الإنجاز",
        style=discord.ButtonStyle.success,
        emoji="✅"
    )
    async def accept(self, interaction, button):

        if not is_reviewer(interaction.user):
            return await interaction.response.send_message(
                "ما عندك صلاحية مراجعة الإنجازات.",
                ephemeral=True
            )

        result = conn.execute("""
            SELECT status FROM achievements
            WHERE id = ?
        """, (self.achievement_id,)).fetchone()

        if not result or result["status"] != "pending":
            return await interaction.response.send_message(
                "تمت مراجعة هذا الطلب مسبقًا.",
                ephemeral=True
            )

        await interaction.response.send_modal(
            PointsModal(self.achievement_id)
        )

    @discord.ui.button(
        label="رفض الإنجاز",
        style=discord.ButtonStyle.danger,
        emoji="❌"
    )
    async def reject(self, interaction, button):

        if not is_reviewer(interaction.user):
            return await interaction.response.send_message(
                "ما عندك صلاحية مراجعة الإنجازات.",
                ephemeral=True
            )

        result = conn.execute("""
            SELECT user_id, status
            FROM achievements
            WHERE id = ?
        """, (self.achievement_id,)).fetchone()

        if not result or result["status"] != "pending":
            return await interaction.response.send_message(
                "تمت مراجعة هذا الطلب مسبقًا.",
                ephemeral=True
            )

        conn.execute("""
            UPDATE achievements
            SET status = 'rejected',
                reviewer_id = ?
            WHERE id = ? AND status = 'pending'
        """, (
            interaction.user.id,
            self.achievement_id
        ))

        conn.commit()

        embed = interaction.message.embeds[0]
        embed.color = discord.Color.red()

        embed.add_field(
            name="حالة الطلب",
            value="تم رفض الإنجاز",
            inline=False
        )

        embed.add_field(
            name="تمت المراجعة بواسطة",
            value=interaction.user.mention,
            inline=True
        )

        await interaction.response.edit_message(
            embed=embed,
            view=None
        )

        member = interaction.guild.get_member(result["user_id"])

        if member:
            await send_dm(
                member,
                "نعتذر، تم رفض طلب الإنجاز الخاص بك."
            )


# =====================================
# مراجعة طلبات الإجازة والاستقالة
# =====================================

class RequestReviewView(discord.ui.View):

    def __init__(self, request_id):
        super().__init__(timeout=None)

        self.request_id = request_id

        self.accept.custom_id = f"request_accept:{request_id}"
        self.reject.custom_id = f"request_reject:{request_id}"

    async def finish_request(self, interaction, accepted):

        if not is_reviewer(interaction.user):
            return await interaction.response.send_message(
                "هذا الإجراء للمراجعين فقط.",
                ephemeral=True
            )

        row = conn.execute("""
            SELECT * FROM requests
            WHERE id = ?
        """, (self.request_id,)).fetchone()

        if not row or row["status"] != "pending":
            return await interaction.response.send_message(
                "تمت مراجعة هذا الطلب مسبقًا.",
                ephemeral=True
            )

        status = "accepted" if accepted else "rejected"

        conn.execute("""
            UPDATE requests
            SET status = ?, reviewer_id = ?
            WHERE id = ? AND status = 'pending'
        """, (
            status,
            interaction.user.id,
            self.request_id
        ))

        conn.commit()

        embed = interaction.message.embeds[0]

        embed.color = (
            discord.Color.green()
            if accepted
            else discord.Color.red()
        )

        embed.add_field(
            name="قرار المراجعة",
            value="مقبول ✅" if accepted else "مرفوض ❌",
            inline=False
        )

        embed.add_field(
            name="تمت المراجعة بواسطة",
            value=interaction.user.mention,
            inline=True
        )

        embed.add_field(
            name="تاريخ المراجعة",
            value=f"<t:{int(current_time().timestamp())}:F>",
            inline=True
        )

        await interaction.response.edit_message(
            embed=embed,
            view=None
        )

        member = interaction.guild.get_member(row["user_id"])

        if member:

            request_name = (
                "الإجازة"
                if row["request_type"] == "leave"
                else "الاستقالة"
            )

            decision = "مقبول ✅" if accepted else "مرفوض ❌"

            await send_dm(
                member,
                f"📋 **تحديث طلبك الإداري**\n\n"
                f"نوع الطلب: {request_name}\n"
                f"رقم الطلب: #{self.request_id}\n"
                f"القرار: {decision}\n"
                f"تمت المراجعة بواسطة: {interaction.user.mention}"
            )

    @discord.ui.button(
        label="قبول الطلب",
        style=discord.ButtonStyle.success,
        emoji="✅"
    )
    async def accept(self, interaction, button):
        await self.finish_request(interaction, True)

    @discord.ui.button(
        label="رفض الطلب",
        style=discord.ButtonStyle.danger,
        emoji="❌"
    )
    async def reject(self, interaction, button):
        await self.finish_request(interaction, False)


# =====================================
# أوامر الإنجازات
# =====================================

@bot.tree.command(name="انجازاتي", description="عرض إنجازاتك ونقاطك")
async def my_achievements(interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر مخصص للإدارة فقط.",
            ephemeral=True
        )

    embed = discord.Embed(title="إنجازاتي", color=discord.Color.blue())

    embed.add_field(name="الإداري", value=interaction.user.mention)
    embed.add_field(
        name="عدد الإنجازات المقبولة",
        value=str(get_achievements_count(interaction.user.id))
    )
    embed.add_field(
        name="مجموع النقاط",
        value=str(get_points(interaction.user.id))
    )

    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="توب", description="عرض أفضل الإداريين بالإنجازات")
async def leaderboard(interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر مخصص للإدارة فقط.",
            ephemeral=True
        )

    rows = conn.execute("""
        SELECT user_id, SUM(points) AS total
        FROM achievements
        WHERE status = 'accepted'
        GROUP BY user_id
        ORDER BY total DESC
        LIMIT 10
    """).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "ما فيه إنجازات مقبولة حتى الآن."
        )

    description = ""

    for index, row in enumerate(rows, 1):
        description += (
            f"**{index}.** <@{row['user_id']}>\n"
            f"النقاط: **{row['total']}**\n\n"
        )

    embed = discord.Embed(
        title="🏆 توب الإنجازات",
        description=description,
        color=discord.Color.gold()
    )

    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="اضافة_انجاز", description="إضافة نقاط لإنجاز إداري يدويًا")
@app_commands.describe(العضو="الإداري", النقاط="عدد النقاط", السبب="سبب الإضافة")
async def add_achievement(interaction, العضو: discord.Member, النقاط: app_commands.Range[int, 1, 100000], السبب: str):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    conn.execute("""
        INSERT INTO achievements
        (user_id, description, image_url, image_hash, points, status, reviewer_id)
        VALUES (?, ?, '', ?, ?, 'accepted', ?)
    """, (
        العضو.id,
        السبب,
        f"manual-{interaction.id}",
        النقاط,
        interaction.user.id
    ))

    conn.commit()

    await interaction.response.send_message(
        f"تمت إضافة **{النقاط}** نقطة إلى {العضو.mention}.\nالسبب: {السبب}"
    )


@bot.tree.command(name="حذف_انجاز_اداري", description="حذف عدد من إنجازات إداري")
@app_commands.describe(العضو="الإداري المطلوب", العدد="عدد الإنجازات المراد حذفها")
async def delete_admin_achievements(interaction, العضو: discord.Member, العدد: app_commands.Range[int, 1, 100]):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    rows = conn.execute("""
        SELECT id, points
        FROM achievements
        WHERE user_id = ? AND status = 'accepted'
        ORDER BY id DESC
        LIMIT ?
    """, (العضو.id, العدد)).fetchall()

    if len(rows) < العدد:
        return await interaction.response.send_message(
            f"هذا الإداري لديه {len(rows)} إنجازات مقبولة فقط.",
            ephemeral=True
        )

    deleted_points = sum(row["points"] for row in rows)
    ids = [row["id"] for row in rows]
    placeholders = ",".join("?" for _ in ids)

    conn.execute(
        f"DELETE FROM achievements WHERE id IN ({placeholders})",
        ids
    )

    conn.commit()

    await interaction.response.send_message(
        f"تم حذف **{العدد}** إنجازات من {العضو.mention}.\n"
        f"النقاط التي أُزيلت: **{deleted_points}**"
    )


@bot.tree.command(name="تصفير_انجازات_اداري", description="تصفير إنجازات إداري")
async def reset_member(interaction, العضو: discord.Member):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    conn.execute(
        "DELETE FROM achievements WHERE user_id = ?",
        (العضو.id,)
    )

    conn.commit()

    await interaction.response.send_message(
        f"تم تصفير إنجازات {العضو.mention}."
    )


@bot.tree.command(name="تصفير_انجازات_الاداره", description="تصفير جميع إنجازات الإدارة")
async def reset_all(interaction):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    conn.execute("DELETE FROM achievements")
    conn.commit()

    await interaction.response.send_message(
        "تم تصفير جميع إنجازات الإدارة."
    )


# =====================================
# إحصائيات الحضور والغياب
# =====================================

@bot.tree.command(name="احصائيات_الحضور_والغياب", description="عرض إحصائيات حضور الإدارة")
async def attendance_statistics(interaction):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    await interaction.response.defer(ephemeral=True)

    members = [
        member for member in interaction.guild.members
        if not member.bot and is_admin(member)
    ]

    total_admins = len(members)

    active_rows = conn.execute("""
        SELECT user_id, start_time
        FROM attendance
        WHERE end_time IS NULL
    """).fetchall()

    active_by_user = {row["user_id"]: row for row in active_rows}
    active_count = len(active_by_user)

    registered_users = conn.execute("""
        SELECT DISTINCT user_id
        FROM attendance
    """).fetchall()

    registered_ids = {row["user_id"] for row in registered_users}

    never_registered = sum(
        1 for member in members
        if member.id not in registered_ids
    )

    total_records = conn.execute(
        "SELECT COUNT(*) FROM attendance"
    ).fetchone()[0]

    total_finished = conn.execute("""
        SELECT COUNT(*)
        FROM attendance
        WHERE end_time IS NOT NULL
    """).fetchone()[0]

    embed = discord.Embed(
        title="📊 إحصائيات الحضور والانصراف",
        color=discord.Color.blue(),
        timestamp=current_time()
    )

    embed.add_field(name="إجمالي الإداريين", value=str(total_admins), inline=True)
    embed.add_field(name="على رأس العمل حاليًا", value=str(active_count), inline=True)
    embed.add_field(name="لم يسجلوا حضورًا", value=str(never_registered), inline=True)
    embed.add_field(name="إجمالي سجلات الحضور", value=str(total_records), inline=True)
    embed.add_field(name="سجلات الانصراف المكتملة", value=str(total_finished), inline=True)

    active_text = ""

    for user_id, row in active_by_user.items():

        member = interaction.guild.get_member(user_id)
        name = member.mention if member else f"<@{user_id}>"

        start = datetime.fromisoformat(row["start_time"])

        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)

        active_text += f"{name} — بدأ <t:{int(start.timestamp())}:R>\n"

    embed.add_field(
        name="الإداريون على رأس العمل",
        value=active_text[:1024] if active_text else "لا يوجد إداريون على رأس العمل.",
        inline=False
    )

    totals = conn.execute("""
        SELECT user_id, SUM(duration) AS total_duration
        FROM attendance
        GROUP BY user_id
        ORDER BY total_duration DESC
        LIMIT 15
    """).fetchall()

    totals_text = ""

    for row in totals:

        member = interaction.guild.get_member(row["user_id"])
        name = member.display_name if member else str(row["user_id"])

        seconds = row["total_duration"] or 0
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60

        totals_text += f"**{name}** — {hours} ساعة و{minutes} دقيقة\n"

    embed.add_field(
        name="أعلى أوقات الحضور المسجلة",
        value=totals_text[:1024] if totals_text else "لا توجد سجلات مكتملة.",
        inline=False
    )

    embed.set_footer(
        text="عدم وجود سجل حضور لا يعني بالضرورة أن الإداري غائب."
    )

    await interaction.followup.send(embed=embed, ephemeral=True)


# =====================================
# نظام الترقيات
# =====================================

@bot.tree.command(name="ترقية", description="ترقية إداري وتوثيق العملية")
@app_commands.describe(
    الإداري="حدد الإداري المراد ترقيته",
    الرتبة_الجديدة="حدد الرتبة الجديدة",
    السبب="اكتب سبب الترقية"
)
async def promote(interaction, الإداري: discord.Member, الرتبة_الجديدة: discord.Role, السبب: str):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    if الرتبة_الجديدة.is_default() or الرتبة_الجديدة.managed:
        return await interaction.response.send_message(
            "لا يمكن استخدام هذه الرتبة.",
            ephemeral=True
        )

    bot_member = interaction.guild.get_member(bot.user.id)

    if not bot_member or not bot_member.guild_permissions.manage_roles:
        return await interaction.response.send_message(
            "البوت لا يملك صلاحية إدارة الرتب.",
            ephemeral=True
        )

    if الرتبة_الجديدة >= bot_member.top_role:
        return await interaction.response.send_message(
            "رتبة البوت يجب أن تكون أعلى من الرتبة المطلوبة.",
            ephemeral=True
        )

    if الإداري.top_role >= bot_member.top_role:
        return await interaction.response.send_message(
            "لا يستطيع البوت تعديل رتب هذا الإداري.",
            ephemeral=True
        )

    if الرتبة_الجديدة in الإداري.roles:
        return await interaction.response.send_message(
            "الإداري يمتلك هذه الرتبة بالفعل.",
            ephemeral=True
        )

    if len(السبب) < 3 or len(السبب) > 1000:
        return await interaction.response.send_message(
            "سبب الترقية يجب أن يكون بين 3 و1000 حرف.",
            ephemeral=True
        )

    await interaction.response.defer(ephemeral=True)

    previous_promotion = conn.execute("""
        SELECT new_role
        FROM promotions
        WHERE user_id = ?
        ORDER BY id DESC
        LIMIT 1
    """, (الإداري.id,)).fetchone()

    old_role_name = (
        previous_promotion["new_role"]
        if previous_promotion
        else "لا توجد ترقية سابقة مسجلة"
    )

    try:
        await الإداري.add_roles(
            الرتبة_الجديدة,
            reason=f"ترقية بواسطة {interaction.user}"
        )

    except discord.Forbidden:
        return await interaction.followup.send(
            "تعذر منح الرتبة. تحقق من ترتيب الرتب.",
            ephemeral=True
        )

    except discord.HTTPException:
        return await interaction.followup.send(
            "حدث خطأ أثناء تنفيذ الترقية.",
            ephemeral=True
        )

    now = current_time()

    conn.execute("""
        INSERT INTO promotions
        (user_id, reviewer_id, old_role, new_role, reason)
        VALUES (?, ?, ?, ?, ?)
    """, (
        الإداري.id,
        interaction.user.id,
        old_role_name,
        الرتبة_الجديدة.name,
        السبب
    ))

    conn.commit()

    embed = discord.Embed(
        title="📋 سجل ترقية إدارية",
        description="تم اعتماد ترقية إدارية جديدة بنجاح.",
        color=discord.Color.green(),
        timestamp=now
    )

    embed.add_field(name="الإداري", value=الإداري.mention, inline=True)
    embed.add_field(name="الرتبة السابقة", value=old_role_name, inline=True)
    embed.add_field(name="الرتبة الجديدة", value=الرتبة_الجديدة.mention, inline=True)
    embed.add_field(name="سبب الترقية", value=السبب, inline=False)
    embed.add_field(name="المراجع المسؤول", value=interaction.user.mention, inline=True)
    embed.add_field(name="تاريخ الترقية", value=f"<t:{int(now.timestamp())}:F>", inline=True)
    embed.add_field(name="الحالة", value="تمت الترقية بنجاح ✅", inline=False)
    embed.set_footer(text="منتدى الصحاري | السجل الإداري")

    channel = await get_channel(PROMOTION_CHANNEL_ID)

    if channel:
        await channel.send(
            content=(
                f"🎉 إعلان ترقية إدارية | SF\n\n"
                f"تعلن إدارة منتدى الصحاري عن ترقية الإداري {الإداري.mention} "
                f"من رتبة **{old_role_name}** إلى رتبة {الرتبة_الجديدة.mention}، "
                f"وذلك تقديراً لجهوده المبذولة وعطائه المستمر داخل الإدارة.\n\n"
                f"نأمل منه مواصلة التميز وتحمل مسؤوليات الرتبة الجديدة، "
                f"ونتمنى له دوام التوفيق والنجاح في مسيرته الإدارية.\n\n"
                f"ألف مبروك الترقية! 🎖️"
            ),
            embed=embed
        )

    await send_dm(
        الإداري,
        f"🎉 تمت ترقيتك!\n"
        f"الرتبة الجديدة: {الرتبة_الجديدة.name}\n"
        f"الرتبة السابقة: {old_role_name}\n"
        f"سبب الترقية: {السبب}\n"
        f"المراجع: {interaction.user}"
    )

    await interaction.followup.send(
        f"تمت ترقية {الإداري.mention} إلى {الرتبة_الجديدة.mention} بنجاح.",
        ephemeral=True
    )


# =====================================
# الملف الإداري
# =====================================

async def build_admin_profile(guild, member):

    points = get_points(member.id)
    count = get_achievements_count(member.id)

    promotions = conn.execute("""
        SELECT old_role, new_role, reason, reviewer_id, created_at
        FROM promotions
        WHERE user_id = ?
        ORDER BY id DESC
        LIMIT 5
    """, (member.id,)).fetchall()

    embed = discord.Embed(
        title="📁 الملف الإداري",
        color=discord.Color.blue()
    )

    embed.add_field(name="الإداري", value=member.mention, inline=False)
    embed.add_field(name="النقاط", value=str(points), inline=True)
    embed.add_field(name="الإنجازات المقبولة", value=str(count), inline=True)

    embed.add_field(
        name="تاريخ الانضمام",
        value=discord.utils.format_dt(member.joined_at, style="F")
        if member.joined_at else "غير معروف",
        inline=False
    )

    roles = [
        role.mention
        for role in reversed(member.roles)
        if not role.is_default()
    ]

    embed.add_field(
        name="الرتب الحالية",
        value=", ".join(roles[:10]) if roles else "لا توجد",
        inline=False
    )

    if promotions:

        text = ""

        for row in promotions:
            text += (
                f"**{row['old_role']} ← {row['new_role']}**\n"
                f"السبب: {row['reason']}\n"
                f"التاريخ: {timestamp_text(row['created_at'])}\n\n"
            )

        embed.add_field(name="آخر الترقيات", value=text[:1024], inline=False)

    else:
        embed.add_field(
            name="سجل الترقيات",
            value="لا توجد ترقيات مسجلة.",
            inline=False
        )

    return embed


@bot.tree.command(name="ملفي_الاداري", description="عرض ملفك الإداري")
async def my_admin_profile(interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للإدارة فقط.",
            ephemeral=True
        )

    embed = await build_admin_profile(interaction.guild, interaction.user)

    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="ملف_اداري", description="عرض الملف الإداري لعضو")
async def admin_profile(interaction, العضو: discord.Member):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    embed = await build_admin_profile(interaction.guild, العضو)

    await interaction.response.send_message(embed=embed, ephemeral=True)


# =====================================
# نظام الحضور والانصراف
# =====================================

@bot.tree.command(name="تسجيل_حضور", description="تسجيل بداية دوامك")
async def attendance_start(interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للإدارة فقط.",
            ephemeral=True
        )

    active = conn.execute("""
        SELECT id FROM attendance
        WHERE user_id = ? AND end_time IS NULL
    """, (interaction.user.id,)).fetchone()

    if active:
        return await interaction.response.send_message(
            "أنت مسجل حضور بالفعل.",
            ephemeral=True
        )

    now = current_time().isoformat()

    conn.execute("""
        INSERT INTO attendance (user_id, start_time)
        VALUES (?, ?)
    """, (interaction.user.id, now))

    conn.commit()

    await interaction.response.send_message(
        f"تم تسجيل حضورك بنجاح.\nوقت الحضور: <t:{int(current_time().timestamp())}:F>",
        ephemeral=True
    )


@bot.tree.command(name="تسجيل_انصراف", description="تسجيل نهاية دوامك")
async def attendance_end(interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للإدارة فقط.",
            ephemeral=True
        )

    active = conn.execute("""
        SELECT id, start_time FROM attendance
        WHERE user_id = ? AND end_time IS NULL
        ORDER BY id DESC LIMIT 1
    """, (interaction.user.id,)).fetchone()

    if not active:
        return await interaction.response.send_message(
            "ما عندك حضور مفتوح لتسجيل الانصراف.",
            ephemeral=True
        )

    start = datetime.fromisoformat(active["start_time"])
    end = current_time()
    duration = int((end - start).total_seconds())

    conn.execute("""
        UPDATE attendance
        SET end_time = ?, duration = ?
        WHERE id = ?
    """, (end.isoformat(), duration, active["id"]))

    conn.commit()

    hours = duration // 3600
    minutes = (duration % 3600) // 60

    await interaction.response.send_message(
        f"تم تسجيل انصرافك.\nمدة دوامك: **{hours} ساعة و{minutes} دقيقة**",
        ephemeral=True
    )


@bot.tree.command(name="سجل_حضوري", description="عرض سجل حضورك")
async def attendance_history(interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للإدارة فقط.",
            ephemeral=True
        )

    rows = conn.execute("""
        SELECT start_time, end_time, duration
        FROM attendance
        WHERE user_id = ?
        ORDER BY id DESC
        LIMIT 10
    """, (interaction.user.id,)).fetchall()

    total = conn.execute("""
        SELECT COALESCE(SUM(duration), 0)
        FROM attendance
        WHERE user_id = ?
    """, (interaction.user.id,)).fetchone()[0]

    description = ""

    for row in rows:

        if row["end_time"]:
            duration = row["duration"] // 60
            status = f"{duration} دقيقة"
        else:
            status = "الحضور مفتوح"

        description += (
            f"البداية: {timestamp_text(row['start_time'])}\n"
            f"النهاية: "
            f"{timestamp_text(row['end_time']) if row['end_time'] else 'لم يتم تسجيل الانصراف'}\n"
            f"المدة: {status}\n\n"
        )

    if not description:
        description = "لا توجد سجلات حضور."

    embed = discord.Embed(
        title="🕒 سجل الحضور",
        description=description[:4000],
        color=discord.Color.blue()
    )

    embed.add_field(
        name="إجمالي الوقت المسجل",
        value=f"{total // 3600} ساعة و{(total % 3600) // 60} دقيقة"
    )

    await interaction.response.send_message(embed=embed, ephemeral=True)


# =====================================
# طلبات الإجازة والاستقالة
# =====================================

@bot.tree.command(name="طلب_اجازة", description="تقديم طلب إجازة")
async def leave_request(interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للإدارة فقط.",
            ephemeral=True
        )

    await interaction.response.send_modal(RequestModal("leave"))


@bot.tree.command(name="طلب_استقالة", description="تقديم طلب استقالة")
async def resignation_request(interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للإدارة فقط.",
            ephemeral=True
        )

    await interaction.response.send_modal(RequestModal("resignation"))


# =====================================
# التنبيهات الإدارية
# =====================================

@bot.tree.command(name="ارسال_تنبيه", description="إرسال تنبيه إداري لعضو")
@app_commands.describe(العضو="العضو الذي تريد تنبيهه", الرسالة="نص التنبيه")
async def send_notification(interaction, العضو: discord.Member, الرسالة: str):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    if len(الرسالة) < 3 or len(الرسالة) > 1500:
        return await interaction.response.send_message(
            "يجب أن تكون الرسالة بين 3 و1500 حرف.",
            ephemeral=True
        )

    conn.execute("""
        INSERT INTO notifications (target_id, sender_id, message)
        VALUES (?, ?, ?)
    """, (العضو.id, interaction.user.id, الرسالة))

    conn.commit()

    await send_dm(
        العضو,
        f"📢 **تنبيه إداري**\n\n{الرسالة}\n\nتم الإرسال بواسطة: {interaction.user}"
    )

    await interaction.response.send_message(
        f"تم تسجيل التنبيه وإرساله إلى {العضو.mention}.",
        ephemeral=True
    )


# =====================================
# السجل الإداري
# =====================================

@bot.tree.command(name="اضافة_سجل", description="إضافة إجراء إلى السجل الإداري")
@app_commands.describe(
    العضو="العضو المستهدف",
    نوع_الإجراء="نوع الإجراء الإداري",
    السبب="سبب الإجراء"
)
async def add_admin_record(interaction, العضو: discord.Member, نوع_الإجراء: str, السبب: str):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    if len(نوع_الإجراء) > 100 or len(السبب) > 1000:
        return await interaction.response.send_message(
            "تأكد من طول نوع الإجراء والسبب.",
            ephemeral=True
        )

    add_admin_log(
        العضو.id,
        interaction.user.id,
        نوع_الإجراء,
        السبب
    )

    await interaction.response.send_message(
        f"تمت إضافة سجل إداري إلى {العضو.mention}.\n"
        f"الإجراء: {نوع_الإجراء}\nالسبب: {السبب}",
        ephemeral=True
    )


@bot.tree.command(name="سجل_اداري", description="عرض السجل الإداري لعضو")
async def show_admin_records(interaction, العضو: discord.Member):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    rows = conn.execute("""
        SELECT action, reason, reviewer_id, created_at
        FROM admin_logs
        WHERE target_id = ?
        ORDER BY id DESC
        LIMIT 10
    """, (العضو.id,)).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "لا توجد سجلات إدارية لهذا العضو.",
            ephemeral=True
        )

    description = ""

    for row in rows:
        description += (
            f"**الإجراء:** {row['action']}\n"
            f"**السبب:** {row['reason']}\n"
            f"**المراجع:** <@{row['reviewer_id']}>\n"
            f"**التاريخ:** {timestamp_text(row['created_at'])}\n\n"
        )

    embed = discord.Embed(
        title=f"السجل الإداري - {العضو}",
        description=description[:4000],
        color=discord.Color.orange()
    )

    await interaction.response.send_message(embed=embed, ephemeral=True)


# =====================================
# نظام إدارة الرتب الجديد
# =====================================

def can_manage_roles(interaction, role):

    guild = interaction.guild

    if guild is None:
        return False, "هذا الأمر يعمل داخل السيرفر فقط."

    bot_member = guild.me

    if bot_member is None:
        return False, "تعذر تحديد عضوية البوت داخل السيرفر."

    if not bot_member.guild_permissions.manage_roles:
        return False, "البوت لا يملك صلاحية إدارة الرتب."

    if role.is_default() or role.managed:
        return False, "لا يمكن إدارة رتبة @everyone أو الرتب المرتبطة بالتكاملات."

    if role >= bot_member.top_role:
        return False, "رتبة البوت يجب أن تكون أعلى من الرتبة المطلوبة."

    return True, None


def role_manager_check(interaction):

    if not isinstance(interaction.user, discord.Member):
        return False

    return has_role(interaction.user, [ROLE_MANAGER_ID])


class ConfirmMassRoleView(discord.ui.View):

    def __init__(self, role, action):
        super().__init__(timeout=60)
        self.role = role
        self.action = action
        self.finished = False

    async def interaction_check(self, interaction):

        if not role_manager_check(interaction):
            await interaction.response.send_message(
                "هذا التأكيد مخصص لحاملي رتبة الإدارة المحددة فقط.",
                ephemeral=True
            )
            return False

        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "الشخص الذي بدأ العملية فقط يستطيع تأكيدها.",
                ephemeral=True
            )
            return False

        return True

    async def on_timeout(self):

        for item in self.children:
            item.disabled = True

        if hasattr(self, "message"):
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(
        label="تأكيد التنفيذ",
        style=discord.ButtonStyle.danger,
        emoji="⚠️"
    )
    async def confirm(self, interaction, button):

        if self.finished:
            return await interaction.response.send_message(
                "تم استخدام هذا التأكيد مسبقًا.",
                ephemeral=True
            )

        self.finished = True

        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild
        bot_member = guild.me

        if not bot_member.guild_permissions.manage_roles:
            return await interaction.followup.send(
                "البوت لا يملك صلاحية إدارة الرتب.",
                ephemeral=True
            )

        if self.role >= bot_member.top_role:
            return await interaction.followup.send(
                "رتبة البوت يجب أن تكون أعلى من الرتبة المطلوبة.",
                ephemeral=True
            )

        members = list(guild.members)

        success = 0
        skipped = 0
        failed = 0

        for member in members:

            if member.bot:
                skipped += 1
                continue

            if member.top_role >= bot_member.top_role:
                skipped += 1
                continue

            if member.id == bot_member.id:
                skipped += 1
                continue

            try:

                if self.action == "add":

                    if self.role in member.roles:
                        skipped += 1
                        continue

                    await member.add_roles(
                        self.role,
                        reason=f"إعطاء رتبة جماعي بواسطة {interaction.user}"
                    )

                else:

                    if self.role not in member.roles:
                        skipped += 1
                        continue

                    await member.remove_roles(
                        self.role,
                        reason=f"إزالة رتبة جماعي بواسطة {interaction.user}"
                    )

                success += 1

            except discord.Forbidden:
                skipped += 1

            except discord.HTTPException:
                failed += 1

        for item in self.children:
            item.disabled = True

        try:
            await interaction.message.edit(view=self)
        except discord.HTTPException:
            pass

        action_text = "إعطاء" if self.action == "add" else "إزالة"

        embed = discord.Embed(
            title=f"نتيجة {action_text} الرتبة للجميع",
            color=discord.Color.green() if failed == 0 else discord.Color.orange(),
            timestamp=current_time()
        )

        embed.add_field(
            name="الرتبة",
            value=self.role.mention,
            inline=False
        )

        embed.add_field(
            name="تم بنجاح",
            value=str(success),
            inline=True
        )

        embed.add_field(
            name="تم تجاوزهم",
            value=str(skipped),
            inline=True
        )

        embed.add_field(
            name="فشل التنفيذ",
            value=str(failed),
            inline=True
        )

        await interaction.followup.send(
            embed=embed,
            ephemeral=True
        )

    @discord.ui.button(
        label="إلغاء",
        style=discord.ButtonStyle.secondary,
        emoji="✖️"
    )
    async def cancel(self, interaction, button):

        self.finished = True

        for item in self.children:
            item.disabled = True

        await interaction.response.edit_message(
            content="تم إلغاء العملية.",
            embed=None,
            view=self
        )


# =====================================
# إعطاء رتبة لعضو
# =====================================

@bot.tree.command(
    name="اعطاء_رتبة",
    description="إعطاء رتبة لعضو محدد"
)
@app_commands.describe(
    العضو="العضو المطلوب",
    الرتبة="الرتبة التي تريد إعطاءها"
)
async def give_role(interaction, العضو: discord.Member, الرتبة: discord.Role):

    if not role_manager_check(interaction):
        return await interaction.response.send_message(
            "هذا الأمر مخصص لحاملي رتبة الإدارة فقط.",
            ephemeral=True
        )

    if العضو.bot:
        return await interaction.response.send_message(
            "لا يمكن استخدام هذا الأمر على البوتات.",
            ephemeral=True
        )

    if العضو.id == interaction.guild.owner_id:
        return await interaction.response.send_message(
            "لا يمكن تعديل رتب مالك السيرفر.",
            ephemeral=True
        )

    if العضو.top_role >= interaction.guild.me.top_role:
        return await interaction.response.send_message(
            "لا يستطيع البوت تعديل رتب هذا العضو بسبب ترتيب الرتب.",
            ephemeral=True
        )

    allowed, error = can_manage_roles(interaction, الرتبة)

    if not allowed:
        return await interaction.response.send_message(
            error,
            ephemeral=True
        )

    if الرتبة in العضو.roles:
        return await interaction.response.send_message(
            "هذا العضو يمتلك الرتبة بالفعل.",
            ephemeral=True
        )

    await interaction.response.defer(ephemeral=True)

    try:
        await العضو.add_roles(
            الرتبة,
            reason=f"إعطاء رتبة بواسطة {interaction.user}"
        )

    except discord.Forbidden:
        return await interaction.followup.send(
            "تعذر إعطاء الرتبة. تحقق من صلاحيات البوت وترتيب الرتب.",
            ephemeral=True
        )

    except discord.HTTPException:
        return await interaction.followup.send(
            "حدث خطأ أثناء إعطاء الرتبة.",
            ephemeral=True
        )

    await interaction.followup.send(
        f"تم إعطاء {العضو.mention} الرتبة {الرتبة.mention} بنجاح.",
        ephemeral=True
    )


# =====================================
# إزالة رتبة من عضو
# =====================================

@bot.tree.command(
    name="ازالة_رتبة",
    description="إزالة رتبة من عضو محدد"
)
@app_commands.describe(
    العضو="العضو المطلوب",
    الرتبة="الرتبة التي تريد إزالتها"
)
async def remove_role(interaction, العضو: discord.Member, الرتبة: discord.Role):

    if not role_manager_check(interaction):
        return await interaction.response.send_message(
            "هذا الأمر مخصص لحاملي رتبة الإدارة فقط.",
            ephemeral=True
        )

    if العضو.bot:
        return await interaction.response.send_message(
            "لا يمكن استخدام هذا الأمر على البوتات.",
            ephemeral=True
        )

    if العضو.id == interaction.guild.owner_id:
        return await interaction.response.send_message(
            "لا يمكن تعديل رتب مالك السيرفر.",
            ephemeral=True
        )

    if العضو.top_role >= interaction.guild.me.top_role:
        return await interaction.response.send_message(
            "لا يستطيع البوت تعديل رتب هذا العضو بسبب ترتيب الرتب.",
            ephemeral=True
        )

    allowed, error = can_manage_roles(interaction, الرتبة)

    if not allowed:
        return await interaction.response.send_message(
            error,
            ephemeral=True
        )

    if الرتبة not in العضو.roles:
        return await interaction.response.send_message(
            "هذا العضو لا يمتلك الرتبة.",
            ephemeral=True
        )

    await interaction.response.defer(ephemeral=True)

    try:
        await العضو.remove_roles(
            الرتبة,
            reason=f"إزالة رتبة بواسطة {interaction.user}"
        )

    except discord.Forbidden:
        return await interaction.followup.send(
            "تعذر إزالة الرتبة. تحقق من صلاحيات البوت وترتيب الرتب.",
            ephemeral=True
        )

    except discord.HTTPException:
        return await interaction.followup.send(
            "حدث خطأ أثناء إزالة الرتبة.",
            ephemeral=True
        )

    await interaction.followup.send(
        f"تمت إزالة الرتبة {الرتبة.mention} من {العضو.mention} بنجاح.",
        ephemeral=True
    )


# =====================================
# إعطاء رتبة لجميع الأعضاء
# =====================================

@bot.tree.command(
    name="اعطاء_رتبة_للجميع",
    description="إعطاء رتبة لجميع أعضاء السيرفر"
)
@app_commands.describe(
    الرتبة="الرتبة التي تريد إعطاءها للجميع"
)
async def give_role_everyone(interaction, الرتبة: discord.Role):

    if not role_manager_check(interaction):
        return await interaction.response.send_message(
            "هذا الأمر مخصص لحاملي رتبة الإدارة فقط.",
            ephemeral=True
        )

    allowed, error = can_manage_roles(interaction, الرتبة)

    if not allowed:
        return await interaction.response.send_message(
            error,
            ephemeral=True
        )

    view = ConfirmMassRoleView(الرتبة, "add")
    view.owner_id = interaction.user.id

    embed = discord.Embed(
        title="⚠️ تأكيد إعطاء رتبة للجميع",
        description=(
            f"هل أنت متأكد من إعطاء الرتبة {الرتبة.mention} "
            f"لجميع الأعضاء القابلين للتعديل في السيرفر؟\n\n"
            "سيتم استثناء البوتات والأعضاء الذين لا يستطيع البوت تعديل رتبهم."
        ),
        color=discord.Color.orange()
    )

    await interaction.response.send_message(
        embed=embed,
        view=view,
        ephemeral=True
    )

    view.message = await interaction.original_response()


# =====================================
# إزالة رتبة من جميع الأعضاء
# =====================================

@bot.tree.command(
    name="ازالة_رتبة_من_الجميع",
    description="إزالة رتبة من جميع أعضاء السيرفر"
)
@app_commands.describe(
    الرتبة="الرتبة التي تريد إزالتها من الجميع"
)
async def remove_role_everyone(interaction, الرتبة: discord.Role):

    if not role_manager_check(interaction):
        return await interaction.response.send_message(
            "هذا الأمر مخصص لحاملي رتبة الإدارة فقط.",
            ephemeral=True
        )

    allowed, error = can_manage_roles(interaction, الرتبة)

    if not allowed:
        return await interaction.response.send_message(
            error,
            ephemeral=True
        )

    view = ConfirmMassRoleView(الرتبة, "remove")
    view.owner_id = interaction.user.id

    embed = discord.Embed(
        title="⚠️ تأكيد إزالة رتبة من الجميع",
        description=(
            f"هل أنت متأكد من إزالة الرتبة {الرتبة.mention} "
            f"من جميع الأعضاء الذين يمتلكونها؟\n\n"
            "سيتم استثناء البوتات والأعضاء الذين لا يستطيع البوت تعديل رتبهم."
        ),
        color=discord.Color.orange()
    )

    await interaction.response.send_message(
        embed=embed,
        view=view,
        ephemeral=True
    )

    view.message = await interaction.original_response()


# =====================================
# تشغيل البوت
# =====================================

@bot.event
async def on_ready():

    print(f"تم تشغيل بوت الإدارة: {bot.user}")

    await setup_achievement_message()


bot.run(TOKEN)
