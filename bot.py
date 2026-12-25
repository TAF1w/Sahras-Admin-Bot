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

# الرومات الصوتية المؤقتة
TEMP_CREATE_CHANNEL_ID = 1576126742483964055
TEMP_CATEGORY_ID = 1584535887814070333
TEMP_DELETE_DELAY = 10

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

# قاعدة بيانات الرومات المؤقتة
conn.execute("""
CREATE TABLE IF NOT EXISTS temp_voice_rooms (
    channel_id INTEGER PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL
)
""")

conn.execute("""
CREATE TABLE IF NOT EXISTS temp_voice_settings (
    channel_id INTEGER PRIMARY KEY,
    locked INTEGER DEFAULT 0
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


def add_copy_fields(embed, name, value, inline=False, chunk_size=950):
    """Add applicant-provided text as Discord copyable code blocks."""
    text_value = str(value if value is not None else "—")
    text_value = text_value.replace("```", "`\u200b``")
    chunks = [text_value[i:i + chunk_size] for i in range(0, len(text_value), chunk_size)] or ["—"]
    for index, chunk in enumerate(chunks):
        field_name = name if index == 0 else f"{name} (تابع {index + 1})"
        embed.add_field(name=field_name[:256], value=f"```\n{chunk}\n```", inline=inline)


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
# نظام الرومات الصوتية المؤقتة
# =====================================

temp_room_delete_tasks = {}


def get_temp_room(channel_id):
    return conn.execute("""
        SELECT * FROM temp_voice_rooms
        WHERE channel_id = ?
    """, (channel_id,)).fetchone()


def save_temp_room(channel_id, owner_id, guild_id):
    conn.execute("""
        INSERT OR REPLACE INTO temp_voice_rooms
        (channel_id, owner_id, guild_id)
        VALUES (?, ?, ?)
    """, (channel_id, owner_id, guild_id))
    conn.commit()


def update_temp_room_owner(channel_id, owner_id):
    conn.execute("""
        UPDATE temp_voice_rooms
        SET owner_id = ?
        WHERE channel_id = ?
    """, (owner_id, channel_id))
    conn.commit()


def delete_temp_room_record(channel_id):
    conn.execute("""
        DELETE FROM temp_voice_rooms
        WHERE channel_id = ?
    """, (channel_id,))

    conn.execute("""
        DELETE FROM temp_voice_settings
        WHERE channel_id = ?
    """, (channel_id,))

    conn.commit()


def is_temp_room_owner(interaction):
    room = get_temp_room(interaction.channel_id)

    return bool(
        room
        and room["owner_id"] == interaction.user.id
    )


def get_temp_room_lock(channel_id):
    row = conn.execute("""
        SELECT locked FROM temp_voice_settings
        WHERE channel_id = ?
    """, (channel_id,)).fetchone()

    return bool(row["locked"]) if row else False


def set_temp_room_lock(channel_id, locked):
    conn.execute("""
        INSERT OR REPLACE INTO temp_voice_settings
        (channel_id, locked)
        VALUES (?, ?)
    """, (channel_id, int(locked)))

    conn.commit()


async def delete_temp_room_after_delay(channel):
    try:
        await asyncio.sleep(TEMP_DELETE_DELAY)

        if channel.members:
            return

        delete_temp_room_record(channel.id)

        try:
            await channel.delete(
                reason="انتهت مهلة الروم الصوتي المؤقت وهو فارغ"
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    except asyncio.CancelledError:
        pass

    finally:
        temp_room_delete_tasks.pop(channel.id, None)


def schedule_temp_room_delete(channel):
    old_task = temp_room_delete_tasks.get(channel.id)

    if old_task and not old_task.done():
        old_task.cancel()

    temp_room_delete_tasks[channel.id] = asyncio.create_task(
        delete_temp_room_after_delay(channel)
    )


def cancel_temp_room_delete(channel_id):
    task = temp_room_delete_tasks.get(channel_id)

    if task and not task.done():
        task.cancel()

    temp_room_delete_tasks.pop(channel_id, None)


class TempRoomNameModal(discord.ui.Modal):

    def __init__(self, channel):
        super().__init__(title="تغيير اسم الروم")
        self.channel = channel

        self.room_name = discord.ui.TextInput(
            label="اسم الروم الجديد",
            placeholder="اكتب الاسم الجديد",
            min_length=2,
            max_length=90,
            required=True
        )

        self.add_item(self.room_name)

    async def on_submit(self, interaction):
        if not is_temp_room_owner(interaction):
            return await interaction.response.send_message(
                "هذه اللوحة مخصصة لمالك الروم فقط.",
                ephemeral=True
            )

        try:
            await self.channel.edit(
                name=f"غرفة・{self.room_name.value.strip()}"
            )

            await interaction.response.send_message(
                "تم تغيير اسم الروم بنجاح.",
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "البوت لا يملك صلاحية تعديل الروم.",
                ephemeral=True
            )

        except discord.HTTPException:
            await interaction.response.send_message(
                "تعذر تغيير اسم الروم.",
                ephemeral=True
            )


class TempRoomLimitModal(discord.ui.Modal):

    def __init__(self, channel):
        super().__init__(title="تحديد عدد الأعضاء")
        self.channel = channel

        self.limit = discord.ui.TextInput(
            label="العدد المطلوب",
            placeholder="اكتب رقمًا من 0 إلى 99",
            min_length=1,
            max_length=2,
            required=True
        )

        self.add_item(self.limit)

    async def on_submit(self, interaction):
        if not is_temp_room_owner(interaction):
            return await interaction.response.send_message(
                "هذه اللوحة مخصصة لمالك الروم فقط.",
                ephemeral=True
            )

        try:
            limit = int(self.limit.value)

            if limit < 0 or limit > 99:
                raise ValueError

        except ValueError:
            return await interaction.response.send_message(
                "اكتب رقمًا صحيحًا من 0 إلى 99.",
                ephemeral=True
            )

        try:
            await self.channel.edit(user_limit=limit)

            await interaction.response.send_message(
                f"تم تحديد عدد الأعضاء إلى **{limit if limit else 'مفتوح'}**.",
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "البوت لا يملك صلاحية تعديل الروم.",
                ephemeral=True
            )

        except discord.HTTPException:
            await interaction.response.send_message(
                "تعذر تعديل عدد الأعضاء.",
                ephemeral=True
            )


class TempRoomMemberSelectView(discord.ui.View):

    def __init__(self, channel_id, action):
        super().__init__(timeout=60)

        self.channel_id = channel_id
        self.action = action

        self.add_item(
            TempRoomUserSelect(channel_id, action)
        )


class TempRoomUserSelect(discord.ui.UserSelect):

    def __init__(self, channel_id, action):
        self.channel_id = channel_id
        self.action = action

        super().__init__(
            placeholder="حدد العضو",
            min_values=1,
            max_values=1
        )

    async def callback(self, interaction):

        room = get_temp_room(self.channel_id)

        if not room or room["owner_id"] != interaction.user.id:
            return await interaction.response.send_message(
                "هذه اللوحة مخصصة لمالك الروم فقط.",
                ephemeral=True
            )

        channel = interaction.guild.get_channel(self.channel_id)

        if not channel:
            return await interaction.response.send_message(
                "الروم غير موجود.",
                ephemeral=True
            )

        member = self.values[0]

        if not isinstance(member, discord.Member):
            member = interaction.guild.get_member(member.id)

        if not member:
            return await interaction.response.send_message(
                "تعذر العثور على العضو.",
                ephemeral=True
            )

        if member.bot:
            return await interaction.response.send_message(
                "لا يمكن تنفيذ هذا الإجراء على البوتات.",
                ephemeral=True
            )

        if member.id == interaction.user.id:
            return await interaction.response.send_message(
                "لا يمكنك تنفيذ هذا الإجراء على نفسك.",
                ephemeral=True
            )

        overwrite = channel.overwrites_for(member)

        try:

            if self.action == "add":
                overwrite.connect = True
                await channel.set_permissions(
                    member,
                    overwrite=overwrite,
                    reason="إضافة عضو إلى الروم المؤقت"
                )

                message = f"تم السماح لـ {member.mention} بدخول الروم."

            elif self.action == "remove":
                overwrite.connect = False
                await channel.set_permissions(
                    member,
                    overwrite=overwrite,
                    reason="إزالة عضو من الروم المؤقت"
                )

                if member.voice and member.voice.channel == channel:
                    await member.move_to(
                        None,
                        reason="إزالة العضو من الروم المؤقت"
                    )

                message = f"تم منع {member.mention} من دخول الروم."

            elif self.action == "mute":
                if not member.voice or member.voice.channel != channel:
                    return await interaction.response.send_message(
                        "العضو ليس داخل الروم.",
                        ephemeral=True
                    )

                overwrite.speak = False
                await channel.set_permissions(
                    member,
                    overwrite=overwrite,
                    reason="كتم عضو في الروم المؤقت"
                )

                message = f"تم كتم {member.mention} داخل الروم."

            elif self.action == "kick":
                if not member.voice or member.voice.channel != channel:
                    return await interaction.response.send_message(
                        "العضو ليس داخل الروم.",
                        ephemeral=True
                    )

                await member.move_to(
                    None,
                    reason="طرد عضو من الروم المؤقت"
                )

                message = f"تم إخراج {member.mention} من الروم."

            elif self.action == "transfer":
                if not member.voice or member.voice.channel != channel:
                    return await interaction.response.send_message(
                        "يجب أن يكون العضو داخل الروم حتى تنقل له الملكية.",
                        ephemeral=True
                    )

                update_temp_room_owner(channel.id, member.id)

                message = (
                    f"تم نقل ملكية الروم إلى {member.mention} بنجاح."
                )

            else:
                return await interaction.response.send_message(
                    "إجراء غير معروف.",
                    ephemeral=True
                )

            await interaction.response.send_message(
                message,
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "البوت لا يملك الصلاحيات اللازمة لتنفيذ هذا الإجراء.",
                ephemeral=True
            )

        except discord.HTTPException:
            await interaction.response.send_message(
                "حدث خطأ أثناء تنفيذ الإجراء.",
                ephemeral=True
            )


class TempRoomControlView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, interaction):

        room = get_temp_room(interaction.channel_id)

        if not room:
            await interaction.response.send_message(
                "هذا الروم غير مسجل كروم مؤقت.",
                ephemeral=True
            )
            return False

        if room["owner_id"] != interaction.user.id:
            await interaction.response.send_message(
                "التحكم في الروم متاح لمالكه فقط.",
                ephemeral=True
            )
            return False

        return True

    @discord.ui.button(
        label="قفل الروم",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="temp_room_lock",
        row=0
    )
    async def lock_room(self, interaction, button):

        channel = interaction.channel
        default_role = interaction.guild.default_role

        overwrite = channel.overwrites_for(default_role)
        overwrite.connect = False

        try:
            await channel.set_permissions(
                default_role,
                overwrite=overwrite,
                reason="قفل الروم المؤقت"
            )

            set_temp_room_lock(channel.id, True)

            await interaction.response.send_message(
                "تم قفل الروم ومنع الأعضاء من الدخول.",
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "البوت لا يملك صلاحية تعديل صلاحيات الروم.",
                ephemeral=True
            )

        except discord.HTTPException:
            await interaction.response.send_message(
                "تعذر قفل الروم.",
                ephemeral=True
            )

    @discord.ui.button(
        label="فتح الروم",
        emoji="🔓",
        style=discord.ButtonStyle.success,
        custom_id="temp_room_unlock",
        row=0
    )
    async def unlock_room(self, interaction, button):

        channel = interaction.channel
        default_role = interaction.guild.default_role

        overwrite = channel.overwrites_for(default_role)
        overwrite.connect = None

        try:
            await channel.set_permissions(
                default_role,
                overwrite=overwrite,
                reason="فتح الروم المؤقت"
            )

            set_temp_room_lock(channel.id, False)

            await interaction.response.send_message(
                "تم فتح الروم والسماح للأعضاء بالدخول.",
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "البوت لا يملك صلاحية تعديل صلاحيات الروم.",
                ephemeral=True
            )

        except discord.HTTPException:
            await interaction.response.send_message(
                "تعذر فتح الروم.",
                ephemeral=True
            )

    @discord.ui.button(
        label="تغيير الاسم",
        emoji="✏️",
        style=discord.ButtonStyle.primary,
        custom_id="temp_room_name",
        row=0
    )
    async def change_name(self, interaction, button):

        await interaction.response.send_modal(
            TempRoomNameModal(interaction.channel)
        )

    @discord.ui.button(
        label="عدد الأعضاء",
        emoji="👥",
        style=discord.ButtonStyle.primary,
        custom_id="temp_room_limit",
        row=0
    )
    async def change_limit(self, interaction, button):

        await interaction.response.send_modal(
            TempRoomLimitModal(interaction.channel)
        )

    @discord.ui.button(
        label="إضافة عضو",
        emoji="➕",
        style=discord.ButtonStyle.success,
        custom_id="temp_room_add",
        row=1
    )
    async def add_member(self, interaction, button):

        await interaction.response.send_message(
            "حدد العضو الذي تريد السماح له بدخول الروم.",
            view=TempRoomMemberSelectView(
                interaction.channel_id,
                "add"
            ),
            ephemeral=True
        )

    @discord.ui.button(
        label="إزالة عضو",
        emoji="➖",
        style=discord.ButtonStyle.secondary,
        custom_id="temp_room_remove",
        row=1
    )
    async def remove_member(self, interaction, button):

        await interaction.response.send_message(
            "حدد العضو الذي تريد منعه من دخول الروم.",
            view=TempRoomMemberSelectView(
                interaction.channel_id,
                "remove"
            ),
            ephemeral=True
        )

    @discord.ui.button(
        label="كتم عضو",
        emoji="🔇",
        style=discord.ButtonStyle.secondary,
        custom_id="temp_room_mute",
        row=1
    )
    async def mute_member(self, interaction, button):

        await interaction.response.send_message(
            "حدد العضو الذي تريد كتمه.",
            view=TempRoomMemberSelectView(
                interaction.channel_id,
                "mute"
            ),
            ephemeral=True
        )

    @discord.ui.button(
        label="طرد عضو",
        emoji="🚪",
        style=discord.ButtonStyle.danger,
        custom_id="temp_room_kick",
        row=1
    )
    async def kick_member(self, interaction, button):

        await interaction.response.send_message(
            "حدد العضو الذي تريد إخراجه من الروم.",
            view=TempRoomMemberSelectView(
                interaction.channel_id,
                "kick"
            ),
            ephemeral=True
        )

    @discord.ui.button(
        label="نقل الملكية",
        emoji="👑",
        style=discord.ButtonStyle.primary,
        custom_id="temp_room_transfer",
        row=2
    )
    async def transfer_owner(self, interaction, button):

        await interaction.response.send_message(
            "حدد العضو الموجود داخل الروم لنقل الملكية إليه.",
            view=TempRoomMemberSelectView(
                interaction.channel_id,
                "transfer"
            ),
            ephemeral=True
        )

    @discord.ui.button(
        label="إعادة ضبط",
        emoji="🔄",
        style=discord.ButtonStyle.secondary,
        custom_id="temp_room_reset",
        row=2
    )
    async def reset_room(self, interaction, button):

        channel = interaction.channel
        default_role = interaction.guild.default_role

        try:
            overwrite = channel.overwrites_for(default_role)

            overwrite.connect = None

            await channel.set_permissions(
                default_role,
                overwrite=overwrite,
                reason="إعادة ضبط إعدادات الروم المؤقت"
            )

            await channel.edit(
                name=f"غرفة・{interaction.user.display_name}",
                user_limit=0
            )

            set_temp_room_lock(channel.id, False)

            await interaction.response.send_message(
                "تمت إعادة ضبط اسم الروم والعدد وفتح الدخول.",
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "البوت لا يملك الصلاحيات اللازمة لإعادة ضبط الروم.",
                ephemeral=True
            )

        except discord.HTTPException:
            await interaction.response.send_message(
                "تعذر إعادة ضبط الروم.",
                ephemeral=True
            )


def temp_room_embed(owner):
    return discord.Embed(
        title="🎙️ إدارة الروم الصوتي",
        description=(
            f"أهلًا {owner.mention}\n\n"
            "هذه لوحة التحكم الخاصة برومك الصوتي.\n"
            "يمكنك إدارة الروم من خلال الأزرار الموجودة بالأسفل.\n\n"
            "🔒 قفل الروم\n"
            "🔓 فتح الروم\n"
            "✏️ تغيير اسم الروم\n"
            "👥 تحديد عدد الأعضاء\n"
            "➕ إضافة عضو\n"
            "➖ إزالة عضو\n"
            "🔇 كتم عضو\n"
            "🚪 طرد عضو\n"
            "👑 نقل الملكية\n"
            "🔄 إعادة ضبط الإعدادات\n\n"
            "**تنبيه:** التحكم متاح لمالك الروم فقط."
        ),
        color=discord.Color.blurple()
    )


async def create_temp_voice_room(member):
    guild = member.guild

    category = guild.get_channel(TEMP_CATEGORY_ID)
    create_channel = guild.get_channel(TEMP_CREATE_CHANNEL_ID)

    if not isinstance(category, discord.CategoryChannel):
        return

    if not isinstance(create_channel, discord.VoiceChannel):
        return

    bot_member = guild.get_member(bot.user.id)

    if not bot_member:
        return

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=True,
            connect=True
        ),
        member: discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            manage_channels=True,
            move_members=True,
            mute_members=True
        ),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            manage_channels=True,
            move_members=True,
            manage_permissions=True
        )
    }

    channel = None

    try:
        channel = await guild.create_voice_channel(
            name=f"غرفة・{member.display_name}",
            category=category,
            overwrites=overwrites,
            reason=f"إنشاء روم مؤقت بواسطة {member}"
        )

        save_temp_room(channel.id, member.id, guild.id)

        await member.move_to(
            channel,
            reason="نقل العضو إلى رومه المؤقت"
        )

        await channel.send(
            embed=temp_room_embed(member),
            view=TempRoomControlView()
        )

    except (discord.Forbidden, discord.HTTPException):
        if channel:
            delete_temp_room_record(channel.id)

            try:
                await channel.delete(
                    reason="فشل إعداد الروم الصوتي المؤقت"
                )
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
intents.guild_messages = True
intents.members = True
intents.message_content = True
intents.voice_states = True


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
        self.add_view(TempRoomControlView())

        # استعادة لوحات ومراجعات التقديمات بعد إعادة تشغيل البوت
        await register_application_views(self)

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


@bot.event
async def on_voice_state_update(member, before, after):

    if member.bot:
        return

    # دخول روم الإنشاء
    if after.channel and after.channel.id == TEMP_CREATE_CHANNEL_ID:
        await create_temp_voice_room(member)

    # إلغاء مؤقت الحذف إذا دخل أحد إلى الروم
    if after.channel and get_temp_room(after.channel.id):
        cancel_temp_room_delete(after.channel.id)

    # إذا أصبح الروم السابق فارغًا، يبدأ مؤقت الحذف
    if before.channel and get_temp_room(before.channel.id):

        if len(before.channel.members) == 0:
            schedule_temp_room_delete(before.channel)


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

        add_copy_fields(embed, "اسم الإداري", admin_name, inline=True)

        embed.add_field(
            name="مقدم الطلب",
            value=interaction.user.mention,
            inline=True
        )

        if is_leave:
            add_copy_fields(embed, "مدة الإجازة", leave_duration)
            add_copy_fields(embed, "سبب الإجازة", reason)
        else:
            add_copy_fields(embed, "سبب الاستقالة", reason)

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
        custom_id="achievement_submit_button_v2",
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
        custom_id="leave_request_button_v2",
        row=0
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
        custom_id="resignation_request_button_v2",
        row=0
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
        super().__init__(title="تقديم إنجازات متعددة")
        self.count = discord.ui.TextInput(
            label="عدد الإنجازات (من 1 إلى 10)",
            placeholder="اكتب رقمًا من 1 إلى 10",
            min_length=1,
            max_length=2,
            required=True
        )
        self.add_item(self.count)

    async def on_submit(self, interaction):
        if not is_admin(interaction.user):
            return await interaction.response.send_message(
                "هذا النموذج مخصص للإدارة فقط.", ephemeral=True
            )
        if interaction.channel_id != COMMAND_CHANNEL_ID:
            return await interaction.response.send_message(
                "استخدم زر التقديم في روم الإنجازات.", ephemeral=True
            )
        try:
            count = int(self.count.value.strip())
        except ValueError:
            return await interaction.response.send_message(
                "اكتب عددًا صحيحًا من 1 إلى 10.", ephemeral=True
            )
        if not 1 <= count <= 10:
            return await interaction.response.send_message(
                "عدد الإنجازات يجب أن يكون من 1 إلى 10.", ephemeral=True
            )
        await interaction.response.send_message(
            f"📩 أرسلت لك خطوات تقديم {count} إنجازات بالخاص. أكملها خلال 10 دقائق لكل خطوة.",
            ephemeral=True,
            delete_after=15
        )
        asyncio.create_task(collect_achievement_batch(interaction.user, count))


async def collect_achievement_batch(user, count):
    """Collect 1-10 descriptions and images in DM, then submit the batch for review."""
    review_channel = await get_channel(REVIEW_CHANNEL_ID)
    if review_channel is None:
        await send_dm(user, "تعذر الوصول إلى روم مراجعة الإنجازات. أبلغ الإدارة.")
        return

    collected = []
    seen_hashes = set()

    def check(message):
        return message.author.id == user.id and isinstance(message.channel, discord.DMChannel)

    try:
        await user.send(
            f"🏆 نظام إنجازات SF\nسترسل {count} إنجازات. لكل إنجاز أرسل الوصف أولاً، ثم صورة مرفقة.\n"
            "لديك 10 دقائق لكل إجابة. اكتب إلغاء لإيقاف العملية."
        )
        for index in range(1, count + 1):
            await user.send(f"**الإنجاز {index}/{count} — الوصف**\nاكتب وصف الإنجاز برسالة واحدة.")
            description_message = await bot.wait_for("message", timeout=600, check=check)
            description = description_message.content.strip()
            if description.casefold() in {"إلغاء", "الغاء", "cancel"}:
                await user.send("تم إلغاء تقديم الإنجازات.")
                return
            if not 3 <= len(description) <= 1000:
                raise ValueError(f"وصف الإنجاز رقم {index} يجب أن يكون بين 3 و1000 حرف.")

            await user.send(f"**الإنجاز {index}/{count} — الصورة**\nأرسل صورة مرفقة لهذا الإنجاز.")
            image_message = await bot.wait_for("message", timeout=600, check=check)
            if image_message.content.strip().casefold() in {"إلغاء", "الغاء", "cancel"}:
                await user.send("تم إلغاء تقديم الإنجازات.")
                return
            if not image_message.attachments:
                raise ValueError(f"لم تُرفق صورة للإنجاز رقم {index}. أعد التقديم وحاول مرة أخرى.")
            attachment = image_message.attachments[0]
            if not (attachment.content_type or "").startswith("image/"):
                raise ValueError(f"مرفق الإنجاز رقم {index} ليس صورة.")
            image_data = await attachment.read()
            image = Image.open(io.BytesIO(image_data))
            image.verify()
            image = Image.open(io.BytesIO(image_data))
            image_hash = str(imagehash.phash(image))
            duplicate = conn.execute("SELECT id FROM achievements WHERE image_hash=?", (image_hash,)).fetchone()
            if duplicate or image_hash in seen_hashes:
                raise ValueError(f"صورة الإنجاز رقم {index} سبق استخدامها. لم يتم إرسال الدفعة؛ أعد التقديم بصور مختلفة.")
            seen_hashes.add(image_hash)
            collected.append({"description": description, "image_url": attachment.url, "image_hash": image_hash})

        # Save all entries only after the complete batch has been collected and validated.
        saved = []
        for item in collected:
            cur = conn.execute(
                "INSERT INTO achievements (user_id,description,image_url,image_hash,status) VALUES (?,?,?,?, 'pending')",
                (user.id, item["description"], item["image_url"], item["image_hash"])
            )
            saved.append((cur.lastrowid, item))
        conn.commit()

        await review_channel.send(
            content="📥 دفعة إنجازات جديدة للمراجعة: " + " ".join(f"<@&{rid}>" for rid in REVIEWER_ROLE_IDS),
            allowed_mentions=discord.AllowedMentions(roles=True)
        )
        for achievement_id, item in saved:
            embed = discord.Embed(title="طلب إنجاز جديد", color=discord.Color.gold())
            embed.add_field(name="الإداري", value=f"<@{user.id}>", inline=False)
            add_copy_fields(embed, "وصف الإنجاز", item["description"])
            embed.add_field(name="رقم الطلب", value=str(achievement_id), inline=True)
            embed.add_field(name="الحالة", value="قيد المراجعة", inline=True)
            embed.set_image(url=item["image_url"])
            await review_channel.send(embed=embed, view=ReviewView(achievement_id))
        await user.send(f"✅ تم إرسال جميع إنجازاتك ({len(saved)}) للمراجعة بنجاح.")

    except asyncio.TimeoutError:
        await send_dm(user, "❌ انتهت مهلة تقديم الإنجازات (10 دقائق). لم تُرسل الدفعة؛ ابدأ من جديد.")
    except (ValueError, discord.HTTPException, OSError) as error:
        await send_dm(user, f"❌ لم تكتمل عملية التقديم: {error}")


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

application_panel_message_lock = asyncio.Lock()


@bot.event
async def on_raw_message_delete(payload):

    # لا نعيد لوحة التقديم إلا إذا كانت الرسالة المحذوفة هي اللوحة المسجلة فعلاً.
    async with application_panel_message_lock:
        deleted_panel = conn.execute(
            "SELECT application_type, channel_id FROM application_panel_messages WHERE message_id=?",
            (payload.message_id,)
        ).fetchone()

        if deleted_panel:
            app_type = deleted_panel["application_type"]
            channel_id = int(deleted_panel["channel_id"])

            if app_type in APPLICATION_TYPES:
                cfg = APPLICATION_TYPES[app_type]
                await asyncio.sleep(2)
                channel = bot.get_channel(channel_id)
                if channel is None:
                    try:
                        channel = await bot.fetch_channel(channel_id)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
                        channel = None
                        print(f"تعذر جلب روم لوحة {cfg['name']}: {error}")

                if channel is not None:
                    try:
                        embed = discord.Embed(
                            title=f"{cfg['emoji']} التقديم على {cfg['name']} | SF",
                            description=(
                                f"{cfg['description']}\n\n"
                                "اضغط الزر بالأسفل لبدء التقديم. سيتم إرسال الأسئلة لك في الخاص."
                            ),
                            color=discord.Color.gold()
                        )
                        embed.set_footer(text="SAHRAS FORUM • SF")
                        replacement = await channel.send(
                            embed=embed,
                            view=ApplicationPanelView(app_type)
                        )
                        conn.execute(
                            "UPDATE application_panel_messages SET channel_id=?, message_id=? WHERE application_type=?",
                            (channel.id, replacement.id, app_type)
                        )
                        conn.commit()
                        print(f"تمت إعادة لوحة تقديم {cfg['name']}. الرقم الجديد: {replacement.id}")
                    except (discord.Forbidden, discord.HTTPException) as error:
                        print(f"تعذر إعادة لوحة تقديم {cfg['name']}: {error}")

    # مراقبة رسالة تقديم الإنجازات القديمة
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
            )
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

    bot_member = guild.get_member(bot.user.id)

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
        self.owner_id = None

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
        bot_member = guild.get_member(bot.user.id)

        if not bot_member or not bot_member.guild_permissions.manage_roles:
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

    bot_member = interaction.guild.get_member(bot.user.id)

    if not bot_member or العضو.top_role >= bot_member.top_role:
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

    bot_member = interaction.guild.get_member(bot.user.id)

    if not bot_member or العضو.top_role >= bot_member.top_role:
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



# =====================================================================
# نظام التقديمات | الهوية الوطنية - الهوست - وزارة الداخلية - البلدية
# =====================================================================

APPLICATION_GUILD_ID = 1475202108457484481
APPLICATION_TIMEOUT = 600
APPLICATION_MAX_IMAGE_SIZE = 8 * 1024 * 1024
BLACKLIST_ROLE_ID = 1475642432413761791

APPLICATION_TYPES = {
    "host": {
        "name": "الهوست", "emoji": "🎙️",
        "panel_channel": 1576510555387330734,
        "review_channel": 1575961144340783134,
        "review_roles": [1576500805886812312, 1576500971373199540],
        "accept_roles": [int(x) for x in os.getenv("APPLICATION_HOST_ACCEPT_ROLE_IDS", "").split(",") if x.strip().isdigit()],
        "description": "التقديم على طاقم الهوست في منتدى الصحاري.",
    },
    "interior": {
        "name": "وزارة الداخلية", "emoji": "🚔",
        "panel_channel": 1576510589620985866,
        "review_channel": 1577125673355575386,
        "review_roles": [1576506076453404772],
        "accept_roles": [int(x) for x in os.getenv("APPLICATION_INTERIOR_ACCEPT_ROLE_IDS", "").split(",") if x.strip().isdigit()],
        "description": "التقديم على وزارة الداخلية.",
    },
    "municipality": {
        "name": "البلدية", "emoji": "🏛️",
        "panel_channel": 1576510761189114036,
        "review_channel": 1575961465771266208,
        "review_roles": [1576504113724915792, 1576503959143718963],
        "accept_roles": [int(x) for x in os.getenv("APPLICATION_MUNICIPALITY_ACCEPT_ROLE_IDS", "").split(",") if x.strip().isdigit()],
        "description": "التقديم على البلدية.",
    },
    "national_id": {
        "name": "الهوية الوطنية", "emoji": "🪪",
        "panel_channel": 1475657914986401792,
        "review_channel": 1475652490392502302,
        "review_roles": [1475642432413761791],
        "accept_roles": [int(x) for x in os.getenv("APPLICATION_NATIONAL_ID_ACCEPT_ROLE_IDS", "").split(",") if x.strip().isdigit()],
        "description": "التقديم على إصدار الهوية الوطنية.",
    },
}

APPLICATION_PLEDGE = "أقسم بالله العظيم أنا {name} أن أحافظ على سرية أكواد الرولات وعدم تسريبها أو مشاركتها مع أي شخص، وألتزم بأنظمة منتدى الصحاري، وأتعهد بعدم العبث بالرولات أو الإساءة إلى أي عضو أو التقليل منه."
HOST_PLEDGE = APPLICATION_PLEDGE
INTERIOR_PLEDGE = APPLICATION_PLEDGE
NATIONAL_ID_PLEDGE = APPLICATION_PLEDGE

APPLICATION_QUESTIONS = {
    "national_id": [
        ("name", "اسمك", "text"),
        ("age", "عمرك", "text"),
        ("roblox_username", "يوزر حسابك في روبلوكس", "roblox"),
        ("roblox_image", "صورة حسابك في روبلوكس", "image"),
        ("server_source", "كيف عرفت السيرفر؟", "text"),
        ("pledge", NATIONAL_ID_PLEDGE, "pledge"),
    ],
    "host": [
        ("name", "الاسم الكريم", "text"),
        ("role_experience", "خبراتك في الرولات", "text"),
        ("police_gamepass", "معك قيم باس الشرطة في عالم / محاكي / GV؟", "text"),
        ("gamepass_image", "أرسل صورة قيم باس عالم / محاكي / GV", "image"),
        ("private_server_image", "أرسل صورة للسيرفر الخاص إذا كان سيرفرك GV (اختياري)", "optional_image"),
        ("pledge", HOST_PLEDGE, "pledge"),
    ],
    "interior": [
        ("name", "الاسم الكريم", "text"),
        ("military_experience", "خبراتك العسكرية", "text"),
        ("previous_work", "هل قد اشتغلت عسكري في سيرفرات أخرى؟ وضّح خبرتك", "text"),
        ("police_package", "هل معك حزمة شرطة؟", "text"),
        ("pledge", INTERIOR_PLEDGE, "pledge"),
    ],
    "municipality": [
        ("name", "الاسم الكريم", "text"),
        ("device", "نوع الجهاز", "text"),
        ("experience", "ما خبراتك؟", "text"),
        ("previous_work", "هل قد اشتغلت في البلدية في سيرفرات أخرى؟", "text"),
        ("commitment", "هل أنت مستعد تتعهد أنك ما تخرب؟", "text"),
        ("pledge", HOST_PLEDGE, "pledge"),
        ("police_package", "هل لديك حزمة شرطة؟", "text"),
    ],
}

conn.execute("""CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    application_type TEXT NOT NULL,
    answers_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    review_message_id INTEGER,
    reviewer_id INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    reviewed_at TEXT
)""")
conn.execute("""CREATE TABLE IF NOT EXISTS application_blacklist (
    user_id INTEGER PRIMARY KEY,
    reason TEXT NOT NULL,
    added_by INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)""")
conn.execute("""CREATE TABLE IF NOT EXISTS national_id_usernames (
    normalized_username TEXT PRIMARY KEY,
    original_username TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    application_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)""")
conn.execute("""CREATE TABLE IF NOT EXISTS application_panel_messages (
    application_type TEXT PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL
)""")
conn.commit()


def application_has_role(member, role_ids):
    return isinstance(member, discord.Member) and any(r.id in role_ids for r in member.roles)


def application_is_blacklisted(user_id):
    return conn.execute("SELECT 1 FROM application_blacklist WHERE user_id=?", (user_id,)).fetchone() is not None


def normalize_roblox_username(value):
    return "".join(value.strip().lstrip("@").split()).casefold()


async def send_application_dm(user, content):
    try:
        await user.send(content)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def receive_application_answer(user, question_type, label):
    if question_type in ("image", "optional_image"):
        instruction = "أرسل صورة كمرفق هنا." if question_type == "image" else "أرسل صورة كمرفق، أو اكتب **تخطي** إذا ما عندك صورة."
    elif question_type == "roblox":
        instruction = "اكتب اسم المستخدم في روبلوكس بدون رابط."
    elif question_type == "pledge":
        instruction = "بعد قراءة الحلف أعلاه، اكتب حلفك أو تعهدك بنفسك للتأكيد. اكتب **رفض** إذا كنت لا توافق وتريد إلغاء التقديم."
    else:
        instruction = "اكتب إجابتك برسالة واحدة."
    await user.send(f"**السؤال:** {label}\n{instruction}\n\nلديك 10 دقائق للإجابة.")

    def check(message):
        return message.author.id == user.id and isinstance(message.channel, discord.DMChannel)

    try:
        message = await bot.wait_for("message", timeout=APPLICATION_TIMEOUT, check=check)
    except asyncio.TimeoutError:
        raise ValueError("انتهى الوقت المحدد للإجابة (10 دقائق).")

    if question_type == "optional_image" and message.content.strip().casefold() in {"تخطي", "skip", "ما عندي"}:
        return "لم يتم إرفاق صورة."
    if question_type in ("image", "optional_image"):
        if not message.attachments:
            raise ValueError("لازم ترسل صورة كمرفق. أعد التقديم وحاول مرة ثانية." if question_type == "image" else "أرسل صورة أو اكتب تخطي.")
        attachment = message.attachments[0]
        if attachment.size > APPLICATION_MAX_IMAGE_SIZE:
            raise ValueError("حجم الصورة أكبر من 8 ميجابايت.")
        if not (attachment.content_type or "").startswith("image/"):
            raise ValueError("المرفق لازم يكون صورة.")
        return attachment.url
    answer = message.content.strip()
    if not answer:
        raise ValueError("الإجابة فارغة.")
    if question_type == "pledge":
        normalized_answer = " ".join(answer.split()).casefold()
        if normalized_answer in {"رفض", "ارفض"}:
            raise ValueError("رفضت الحلف، لذلك تم إلغاء التقديم.")
    if len(answer) > 1500:
        raise ValueError("الإجابة طويلة جدًا، الحد 1500 حرف.")
    return answer


async def run_application(interaction, application_type):
    cfg = APPLICATION_TYPES[application_type]
    user = interaction.user
    if application_is_blacklisted(user.id):
        return await interaction.response.send_message("⛔ أنت موجود في البلاك ليست ولا يمكنك التقديم على أي قسم.", ephemeral=True)
    existing = conn.execute("SELECT id FROM applications WHERE user_id=? AND application_type=? AND status='pending'", (user.id, application_type)).fetchone()
    if existing:
        return await interaction.response.send_message("لديك تقديم قيد المراجعة لهذا القسم بالفعل.", ephemeral=True)
    if application_type == "national_id":
        # لا يسمح بتقديم هوية ثانية للحساب نفسه، حتى لو كان الطلب السابق مرفوضًا.
        old = conn.execute("SELECT id FROM applications WHERE user_id=? AND application_type='national_id' LIMIT 1", (user.id,)).fetchone()
        if old:
            return await interaction.response.send_message("سبق لك تقديم طلب هوية وطنية، ولا يمكن تكرار التقديم.", ephemeral=True)
    await interaction.response.send_message("📩 أرسلت لك أسئلة التقديم بالخاص. أكملها خلال 10 دقائق لكل سؤال.", ephemeral=True)
    try:
        await user.send(f"**نظام تقديم {cfg['name']} | SF**\nجاوب عن الأسئلة بالترتيب. تقدر تلغي بكتابة رفض عند سؤال التعهد.")
    except discord.Forbidden:
        return await interaction.followup.send("ما قدرت أراسلك بالخاص. فعّل استقبال الرسائل الخاصة من أعضاء السيرفر ثم حاول.", ephemeral=True)

    answers = {}
    try:
        for key, label, qtype in APPLICATION_QUESTIONS[application_type]:
            if qtype == "pledge":
                applicant_name = answers.get("name", "").strip()
                if not applicant_name:
                    raise ValueError("تعذر تحديد اسمك لإعداد الحلف. أعد التقديم.")
                label = APPLICATION_PLEDGE.format(name=applicant_name)
            answers[key] = await receive_application_answer(user, qtype, label)
    except ValueError as exc:
        await send_application_dm(user, f"❌ تم إلغاء التقديم: {exc}")
        return
    except discord.HTTPException:
        await send_application_dm(user, "❌ تعذر إكمال التقديم بسبب مشكلة في الرسائل. حاول لاحقًا.")
        return

    if application_is_blacklisted(user.id):
        await send_application_dm(user, "⛔ تم إيقاف التقديم بسبب إضافتك إلى البلاك ليست.")
        return
    if application_type == "national_id":
        normalized = normalize_roblox_username(answers.get("roblox_username", ""))
        if not normalized:
            await send_application_dm(user, "❌ اسم روبلوكس غير صالح.")
            return
        if conn.execute("SELECT 1 FROM national_id_usernames WHERE normalized_username=?", (normalized,)).fetchone():
            await send_application_dm(user, "❌ اسم حساب روبلوكس هذا سبق استخدامه في طلب هوية ولا يمكن استخدامه مرة أخرى.")
            return

    cur = conn.execute("INSERT INTO applications (guild_id,user_id,application_type,answers_json) VALUES (?,?,?,?)", (APPLICATION_GUILD_ID, user.id, application_type, __import__('json').dumps(answers, ensure_ascii=False)))
    application_id = cur.lastrowid
    if application_type == "national_id":
        conn.execute("INSERT INTO national_id_usernames (normalized_username,original_username,user_id,application_id) VALUES (?,?,?,?)", (normalize_roblox_username(answers['roblox_username']), answers['roblox_username'], user.id, application_id))
    conn.commit()

    review_channel = bot.get_channel(cfg["review_channel"])
    if review_channel is None:
        try:
            review_channel = await bot.fetch_channel(cfg["review_channel"])
        except discord.HTTPException:
            conn.execute("UPDATE applications SET status='error' WHERE id=?", (application_id,)); conn.commit()
            return await send_application_dm(user, "❌ تعذر إرسال طلبك لقناة المراجعة. تواصل مع الإدارة.")
    embed = discord.Embed(title=f"📋 تقديم {cfg['name']} | SF", color=discord.Color.gold(), timestamp=datetime.now(timezone.utc))
    embed.add_field(name="المتقدم", value=f"{user.mention}\n`{user.id}`", inline=False)
    embed.add_field(name="رقم الطلب", value=f"`#{application_id}`", inline=True)
    embed.add_field(name="الحالة", value="🟡 قيد المراجعة", inline=True)
    for key, label, qtype in APPLICATION_QUESTIONS[application_type]:
        if qtype == "pledge":
            applicant_name = answers.get("name", "").strip()
            formatted_pledge = APPLICATION_PLEDGE.format(name=applicant_name or "المتقدم")
            add_copy_fields(embed, "الحلف المعروض من البوت", formatted_pledge)
            add_copy_fields(embed, "الحلف أو التعهد الذي كتبه المتقدم", answers.get(key, "—"))
        elif qtype in ("image", "optional_image"):
            value = answers.get(key, "—")
            if str(value).startswith("http"):
                embed.add_field(name=label[:256], value=f"[عرض الصورة]({value})", inline=False)
            else:
                add_copy_fields(embed, label, value)
        else:
            add_copy_fields(embed, label, answers.get(key, "—"))
    embed.set_footer(text=f"SF Applications • {application_type} • {application_id}")
    view = ApplicationReviewView(application_id)
    reviewer_mentions = " ".join(f"<@&{role_id}>" for role_id in cfg["review_roles"])
    msg = await review_channel.send(
        content=reviewer_mentions,
        embed=embed,
        view=view,
        allowed_mentions=discord.AllowedMentions(roles=True)
    )
    conn.execute("UPDATE applications SET review_message_id=? WHERE id=?", (msg.id, application_id)); conn.commit()
    await send_application_dm(user, f"✅ تم استلام تقديمك على **{cfg['name']}** بنجاح. رقم الطلب: **#{application_id}**. انتظر قرار المراجعين.")


class ApplicationPanelView(discord.ui.View):
    def __init__(self, application_type):
        super().__init__(timeout=None)
        self.application_type = application_type
        cfg = APPLICATION_TYPES[application_type]
        button = discord.ui.Button(label=f"تقديم {cfg['name']}", emoji=cfg['emoji'], style=discord.ButtonStyle.primary, custom_id=f"sf:application:apply:{application_type}")
        button.callback = self.apply_callback
        self.add_item(button)

    async def apply_callback(self, interaction):
        await run_application(interaction, self.application_type)


class ApplicationReviewView(discord.ui.View):
    def __init__(self, application_id):
        super().__init__(timeout=None)
        self.application_id = application_id
        for label, decision, style in (("قبول", "accepted", discord.ButtonStyle.success), ("رفض", "rejected", discord.ButtonStyle.danger)):
            button = discord.ui.Button(label=label, style=style, custom_id=f"sf:application:{decision}:{application_id}")
            button.callback = self.make_callback(decision)
            self.add_item(button)

    def make_callback(self, decision):
        async def callback(interaction):
            row = conn.execute("SELECT * FROM applications WHERE id=?", (self.application_id,)).fetchone()
            if not row:
                return await interaction.response.send_message("الطلب غير موجود.", ephemeral=True)
            cfg = APPLICATION_TYPES[row['application_type']]
            if not application_has_role(interaction.user, cfg['review_roles']):
                return await interaction.response.send_message("ما عندك صلاحية مراجعة هذا النوع من التقديمات.", ephemeral=True)
            if row['status'] != 'pending':
                return await interaction.response.send_message("تمت مراجعة هذا الطلب مسبقًا.", ephemeral=True)
            conn.execute("UPDATE applications SET status=?,reviewer_id=?,reviewed_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending'", (decision, interaction.user.id, self.application_id)); conn.commit()
            member = interaction.guild.get_member(row['user_id'])
            role_ids = list(cfg['accept_roles'])
            if decision == 'accepted' and row['application_type'] == 'national_id':
                role_ids.extend([1475449524708311222, 1575597527170813953])
            role_ids = list(dict.fromkeys(role_ids))
            role_result = ""
            if decision == 'accepted' and member and role_ids:
                roles = [interaction.guild.get_role(rid) for rid in role_ids]
                roles = [role for role in roles if role]
                try:
                    if roles: await member.add_roles(*roles, reason=f"قبول تقديم #{self.application_id} بواسطة {interaction.user}")
                    role_result = " وتم منح الرتب المحددة." if roles else " لكن لم يتم العثور على الرتب المحددة."
                except discord.Forbidden:
                    role_result = " تعذر منح الرتب بسبب صلاحيات البوت."
            embed = interaction.message.embeds[0] if interaction.message.embeds else discord.Embed(title=f"طلب #{self.application_id}")
            embed.color = discord.Color.green() if decision == 'accepted' else discord.Color.red()
            embed.add_field(name="نتيجة المراجعة", value=("✅ مقبول" if decision == 'accepted' else "❌ مرفوض") + f"\nبواسطة {interaction.user.mention}{role_result}", inline=False)
            for item in self.children: item.disabled = True
            await interaction.response.edit_message(embed=embed, view=self)
            user = bot.get_user(row['user_id']) or await bot.fetch_user(row['user_id'])
            result_text = "تم قبول" if decision == 'accepted' else "تم رفض"
            await send_application_dm(user, f"{('✅' if decision == 'accepted' else '❌')} {result_text} تقديمك على **{cfg['name']}**. رقم الطلب: **#{self.application_id}**.{role_result}")
        return callback


async def register_application_views(client):
    for app_type in APPLICATION_TYPES:
        client.add_view(ApplicationPanelView(app_type))
    rows = conn.execute("SELECT id FROM applications WHERE status='pending'").fetchall()
    for row in rows:
        client.add_view(ApplicationReviewView(row['id']))


async def initialize_application_system():
    if not bot.is_ready():
        return

    guild = bot.get_guild(APPLICATION_GUILD_ID)
    if guild is None:
        print("تعذر العثور على سيرفر التقديمات.")
        return

    for app_type, cfg in APPLICATION_TYPES.items():
        channel = guild.get_channel(cfg['panel_channel'])
        if channel is None:
            try:
                channel = await bot.fetch_channel(cfg['panel_channel'])
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
                print(f"تعذر جلب روم {cfg['name']}: {error}")
                continue

        expected_title = f"{cfg['emoji']} التقديم على {cfg['name']} | SF"
        saved = conn.execute(
            "SELECT message_id FROM application_panel_messages WHERE application_type=?",
            (app_type,)
        ).fetchone()

        message = None
        if saved:
            try:
                message = await channel.fetch_message(int(saved['message_id']))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError, TypeError):
                message = None

        # إذا كان سجل قاعدة البيانات مفقوداً أو قديماً، نبحث عن لوحة موجودة قبل إرسال أخرى.
        existing_panels = []
        try:
            async for old_message in channel.history(limit=100):
                if old_message.author.id != bot.user.id or not old_message.embeds:
                    continue
                if old_message.embeds[0].title == expected_title:
                    existing_panels.append(old_message)
        except (discord.Forbidden, discord.HTTPException) as error:
            print(f"تعذر فحص رسائل روم {cfg['name']}: {error}")

        if message is None and existing_panels:
            message = existing_panels[0]

        # إزالة النسخ الزائدة التي تراكمت من التشغيلات السابقة.
        keep_id = message.id if message else None
        for old_message in existing_panels:
            if old_message.id != keep_id:
                try:
                    await old_message.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

        if message is None:
            embed = discord.Embed(
                title=expected_title,
                description=f"{cfg['description']}\n\nاضغط الزر بالأسفل لبدء التقديم. سيتم إرسال الأسئلة لك في الخاص.",
                color=discord.Color.gold()
            )
            embed.set_footer(text="SAHRAS FORUM • SF")
            message = await channel.send(embed=embed, view=ApplicationPanelView(app_type))
        else:
            # تحديث اللوحة الموجودة وإعادة ربط أزرارها دون إنشاء نسخة جديدة.
            try:
                await message.edit(view=ApplicationPanelView(app_type))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                embed = discord.Embed(
                    title=expected_title,
                    description=f"{cfg['description']}\n\nاضغط الزر بالأسفل لبدء التقديم. سيتم إرسال الأسئلة لك في الخاص.",
                    color=discord.Color.gold()
                )
                embed.set_footer(text="SAHRAS FORUM • SF")
                message = await channel.send(embed=embed, view=ApplicationPanelView(app_type))

        conn.execute(
            "INSERT OR REPLACE INTO application_panel_messages(application_type,channel_id,message_id) VALUES (?,?,?)",
            (app_type, channel.id, message.id)
        )
        conn.commit()
        print(f"لوحة {cfg['name']} جاهزة. الرقم: {message.id}")


@bot.tree.command(name="بلاك_ليست", description="إضافة عضو إلى البلاك ليست ومنعه من جميع التقديمات")
@app_commands.describe(العضو="العضو المراد حظره من التقديمات", السبب="سبب الإضافة")
async def application_blacklist_command(interaction: discord.Interaction, العضو: discord.Member, السبب: str):
    if not application_has_role(interaction.user, [BLACKLIST_ROLE_ID]):
        return await interaction.response.send_message("هذا الأمر مخصص لرتبة قبول تقديم الهوية الوطنية فقط.", ephemeral=True)
    if العضو.bot:
        return await interaction.response.send_message("لا يمكن إضافة بوت إلى البلاك ليست.", ephemeral=True)
    conn.execute("INSERT OR REPLACE INTO application_blacklist(user_id,reason,added_by) VALUES (?,?,?)", (العضو.id, السبب[:1000], interaction.user.id)); conn.commit()
    await interaction.response.send_message(f"⛔ تمت إضافة {العضو.mention} إلى البلاك ليست ومنعه من جميع التقديمات.\nالسبب: {discord.utils.escape_markdown(السبب[:1000])}", ephemeral=True)
    await send_application_dm(العضو, "⛔ تم إدراجك في البلاك ليست الخاصة بتقديمات SF، ولن تتمكن من التقديم على أي قسم.")


@bot.tree.command(name="ازالة_بلاك_ليست", description="إزالة عضو من البلاك ليست")
@app_commands.describe(العضو="العضو المراد إزالة الحظر عنه")
async def application_unblacklist_command(interaction: discord.Interaction, العضو: discord.Member):
    if not application_has_role(interaction.user, [BLACKLIST_ROLE_ID]):
        return await interaction.response.send_message("هذا الأمر مخصص لرتبة قبول تقديم الهوية الوطنية فقط.", ephemeral=True)
    cur = conn.execute("DELETE FROM application_blacklist WHERE user_id=?", (العضو.id,)); conn.commit()
    if cur.rowcount:
        await interaction.response.send_message(f"تمت إزالة {العضو.mention} من البلاك ليست.", ephemeral=True)
        await send_application_dm(العضو, "تمت إزالة اسمك من البلاك ليست، ويمكنك التقديم وفق شروط الأقسام.")
    else:
        await interaction.response.send_message("العضو غير موجود في البلاك ليست.", ephemeral=True)


@bot.tree.command(name="فحص_بلاك_ليست", description="التحقق من حالة عضو في البلاك ليست")
@app_commands.describe(العضو="العضو المراد فحصه")
async def application_check_blacklist(interaction: discord.Interaction, العضو: discord.Member):
    if not application_has_role(interaction.user, [BLACKLIST_ROLE_ID]):
        return await interaction.response.send_message("هذا الأمر مخصص لرتبة قبول تقديم الهوية الوطنية فقط.", ephemeral=True)
    row = conn.execute("SELECT reason,added_by,created_at FROM application_blacklist WHERE user_id=?", (العضو.id,)).fetchone()
    if row:
        await interaction.response.send_message(f"⛔ {العضو.mention} موجود في البلاك ليست.\nالسبب: {row['reason']}\nأضيف بواسطة: <@{row['added_by']}>\nالتاريخ: {row['created_at']}", ephemeral=True)
    else:
        await interaction.response.send_message(f"✅ {العضو.mention} غير موجود في البلاك ليست.", ephemeral=True)

# =====================================
# تشغيل البوت
# =====================================

@bot.event
async def on_ready():

    print(f"تم تشغيل بوت الإدارة: {bot.user}")

    await setup_achievement_message()
    await initialize_application_system()


bot.run(TOKEN)
