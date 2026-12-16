import os
import io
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
PROMOTION_CHANNEL_ID = 1575282133310767275

ADMIN_ROLE_ID = 1475642432413761791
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
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
""")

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

conn.commit()


# =====================================
# الدوال المساعدة
# =====================================

def has_role(member, role_ids):
    return any(role.id in role_ids for role in member.roles)


def is_admin(member):
    return has_role(member, [ADMIN_ROLE_ID])


def is_reviewer(member):
    return has_role(member, REVIEWER_ROLE_IDS)


def is_staff(member):
    return is_admin(member) or is_reviewer(member)


def in_command_channel(interaction):
    return interaction.channel_id == COMMAND_CHANNEL_ID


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


def current_time():
    return datetime.now(timezone.utc)


def timestamp_text(value):
    try:
        dt = datetime.fromisoformat(value)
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


# =====================================
# تشغيل البوت
# =====================================

intents = discord.Intents.default()
intents.members = True


class AchievementBot(commands.Bot):

    async def setup_hook(self):

        # إعادة تسجيل أزرار الإنجازات المعلقة
        achievement_rows = conn.execute("""
            SELECT id FROM achievements
            WHERE status = 'pending'
        """).fetchall()

        for row in achievement_rows:
            self.add_view(ReviewView(row["id"]))

        # إعادة تسجيل أزرار الطلبات المعلقة
        request_rows = conn.execute("""
            SELECT id FROM requests
            WHERE status = 'pending'
        """).fetchall()

        for row in request_rows:
            self.add_view(RequestReviewView(row["id"]))

        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()


bot = AchievementBot(
    command_prefix="!",
    intents=intents
)


@bot.event
async def on_ready():
    print(f"تم تشغيل بوت الإدارة: {bot.user}")


# =====================================
# نظام الإنجازات
# =====================================

class AchievementDescriptionModal(discord.ui.Modal):

    def __init__(self, attachment):
        super().__init__(title="تقديم إنجاز جديد")

        self.attachment = attachment

        self.description = discord.ui.TextInput(
            label="وش الإنجاز اللي سويته؟",
            placeholder="اكتب شرح الإنجاز هنا...",
            style=discord.TextStyle.paragraph,
            min_length=3,
            max_length=1000,
            required=True
        )

        self.add_item(self.description)

    async def on_submit(self, interaction):

        await interaction.response.defer(ephemeral=True)

        try:
            image_data = await self.attachment.read()
            image = Image.open(io.BytesIO(image_data))
            image_hash = str(imagehash.phash(image))

        except Exception:
            return await interaction.followup.send(
                "تعذر قراءة الصورة، تأكد أنها صورة صحيحة.",
                ephemeral=True
            )

        duplicate = conn.execute("""
            SELECT id FROM achievements
            WHERE image_hash = ?
        """, (image_hash,)).fetchone()

        if duplicate:
            return await interaction.followup.send(
                "هذه الصورة سبق استخدامها في طلب إنجاز.",
                ephemeral=True
            )

        cursor = conn.execute("""
            INSERT INTO achievements
            (user_id, description, image_url, image_hash, status)
            VALUES (?, ?, ?, ?, 'pending')
        """, (
            interaction.user.id,
            self.description.value,
            self.attachment.url,
            image_hash
        ))

        conn.commit()
        achievement_id = cursor.lastrowid

        embed = discord.Embed(
            title="طلب إنجاز جديد",
            color=discord.Color.gold()
        )

        embed.add_field(
            name="الإداري",
            value=interaction.user.mention,
            inline=False
        )

        embed.add_field(
            name="وصف الإنجاز",
            value=self.description.value,
            inline=False
        )

        embed.add_field(
            name="رقم الطلب",
            value=str(achievement_id)
        )

        embed.set_image(url=self.attachment.url)

        channel = await get_channel(COMMAND_CHANNEL_ID)

        if channel:
            await channel.send(
                content=" ".join(
                    f"<@&{role_id}>"
                    for role_id in REVIEWER_ROLE_IDS
                ),
                embed=embed,
                view=ReviewView(achievement_id)
            )

        await interaction.followup.send(
            "تم إرسال إنجازك للمراجعة.",
            ephemeral=True
        )


class PointsModal(discord.ui.Modal):

    def __init__(self, achievement_id):
        super().__init__(title="قبول الإنجاز")

        self.achievement_id = achievement_id

        self.points = discord.ui.TextInput(
            label="كم نقطة تبي تضيف للإداري؟",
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
            WHERE id = ?
        """, (points, interaction.user.id, self.achievement_id))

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
            WHERE id = ?
        """, (interaction.user.id, self.achievement_id))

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


@bot.tree.command(name="انجاز", description="تقديم إنجاز جديد للإدارة")
@app_commands.describe(الصورة="ارفع صورة الإنجاز")
async def achievement(interaction, الصورة: discord.Attachment):

    if not in_command_channel(interaction):
        return await interaction.response.send_message(
            "استخدم الأمر في روم الإنجازات المخصص.",
            ephemeral=True
        )

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر مخصص للإدارة فقط.",
            ephemeral=True
        )

    if not الصورة.content_type or not الصورة.content_type.startswith("image/"):
        return await interaction.response.send_message(
            "لازم ترفع صورة.",
            ephemeral=True
        )

    await interaction.response.send_modal(
        AchievementDescriptionModal(الصورة)
    )


@bot.tree.command(name="انجازاتي", description="عرض إنجازاتك ونقاطك")
async def my_achievements(interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر مخصص للإدارة فقط.",
            ephemeral=True
        )

    embed = discord.Embed(
        title="إنجازاتي",
        color=discord.Color.blue()
    )

    embed.add_field(name="الإداري", value=interaction.user.mention)
    embed.add_field(
        name="عدد الإنجازات المقبولة",
        value=str(get_achievements_count(interaction.user.id))
    )
    embed.add_field(
        name="مجموع النقاط",
        value=str(get_points(interaction.user.id))
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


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
async def add_achievement(interaction, العضو: discord.Member,
                          النقاط: app_commands.Range[int, 1, 100000],
                          السبب: str):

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
# نظام الترقيات ونموذج الترقية
# =====================================

@bot.tree.command(name="ترقية", description="ترقية إداري وتوثيق العملية")
@app_commands.describe(
    الإداري="حدد الإداري المراد ترقيته",
    الرتبة_الجديدة="حدد الرتبة الجديدة",
    السبب="اكتب سبب الترقية"
)
async def promote(interaction, الإداري: discord.Member,
                  الرتبة_الجديدة: discord.Role, السبب: str):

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

    bot_member = interaction.guild.me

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

    old_role = max(
        [role for role in الإداري.roles if not role.is_default()],
        key=lambda role: role.position,
        default=None
    )

    old_role_name = old_role.name if old_role else "لا توجد رتبة سابقة"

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
            content=الإداري.mention,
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
        role.mention for role in reversed(member.roles)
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

        embed.add_field(
            name="آخر الترقيات",
            value=text[:1024],
            inline=False
        )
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

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


@bot.tree.command(name="ملف_اداري", description="عرض الملف الإداري لعضو")
async def admin_profile(interaction, العضو: discord.Member):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    embed = await build_admin_profile(interaction.guild, العضو)

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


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
            f"النهاية: {timestamp_text(row['end_time']) if row['end_time'] else 'لم يتم تسجيل الانصراف'}\n"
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

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


# =====================================
# طلبات الإجازة والاستقالة
# =====================================

class RequestModal(discord.ui.Modal):

    def __init__(self, request_type):
        title = "طلب إجازة" if request_type == "leave" else "طلب استقالة"
        super().__init__(title=title)

        self.request_type = request_type

        if request_type == "leave":
            self.start_date = discord.ui.TextInput(
                label="تاريخ بداية الإجازة",
                placeholder="مثال: 2026-12-20",
                max_length=30
            )

            self.end_date = discord.ui.TextInput(
                label="تاريخ نهاية الإجازة",
                placeholder="مثال: 2026-12-25",
                max_length=30
            )

            self.add_item(self.start_date)
            self.add_item(self.end_date)

        self.reason = discord.ui.TextInput(
            label="السبب",
            placeholder="اكتب سبب الطلب...",
            style=discord.TextStyle.paragraph,
            min_length=3,
            max_length=1000
        )

        self.add_item(self.reason)

    async def on_submit(self, interaction):

        start_date = self.start_date.value if self.request_type == "leave" else None
        end_date = self.end_date.value if self.request_type == "leave" else None

        if self.request_type == "leave":
            try:
                start = datetime.strptime(start_date, "%Y-%m-%d")
                end = datetime.strptime(end_date, "%Y-%m-%d")

                if end < start:
                    return await interaction.response.send_message(
                        "تاريخ نهاية الإجازة يجب أن يكون بعد تاريخ بدايتها.",
                        ephemeral=True
                    )
            except ValueError:
                return await interaction.response.send_message(
                    "اكتب التاريخ بالصيغة YYYY-MM-DD.",
                    ephemeral=True
                )

        cursor = conn.execute("""
            INSERT INTO requests
            (user_id, request_type, reason, start_date, end_date)
            VALUES (?, ?, ?, ?, ?)
        """, (
            interaction.user.id,
            self.request_type,
            self.reason.value,
            start_date,
            end_date
        ))

        conn.commit()

        request_id = cursor.lastrowid

        title = "طلب إجازة جديد" if self.request_type == "leave" else "طلب استقالة جديد"

        embed = discord.Embed(
            title=title,
            color=discord.Color.gold()
        )

        embed.add_field(name="مقدم الطلب", value=interaction.user.mention, inline=False)

        if self.request_type == "leave":
            embed.add_field(name="بداية الإجازة", value=start_date, inline=True)
            embed.add_field(name="نهاية الإجازة", value=end_date, inline=True)

        embed.add_field(name="السبب", value=self.reason.value, inline=False)
        embed.add_field(name="رقم الطلب", value=str(request_id), inline=True)
        embed.add_field(name="الحالة", value="قيد المراجعة", inline=True)

        channel = await get_channel(COMMAND_CHANNEL_ID)

        if channel:
            await channel.send(
                content=" ".join(
                    f"<@&{role_id}>"
                    for role_id in REVIEWER_ROLE_IDS
                ),
                embed=embed,
                view=RequestReviewView(request_id)
            )

        await interaction.response.send_message(
            "تم إرسال طلبك للمراجعين.",
            ephemeral=True
        )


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
            WHERE id = ?
        """, (status, interaction.user.id, self.request_id))

        conn.commit()

        embed = interaction.message.embeds[0]
        embed.color = discord.Color.green() if accepted else discord.Color.red()

        embed.add_field(
            name="قرار المراجعة",
            value="مقبول ✅" if accepted else "مرفوض ❌",
            inline=False
        )

        embed.add_field(
            name="تمت المراجعة بواسطة",
            value=interaction.user.mention,
            inline=False
        )

        await interaction.response.edit_message(
            embed=embed,
            view=None
        )

        member = interaction.guild.get_member(row["user_id"])

        if member:
            if row["request_type"] == "leave":
                request_name = "الإجازة"
            else:
                request_name = "الاستقالة"

            await send_dm(
                member,
                f"تمت مراجعة طلب {request_name} الخاص بك.\n"
                f"القرار: {'مقبول' if accepted else 'مرفوض'}."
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


@bot.tree.command(name="طلب_اجازة", description="تقديم طلب إجازة")
async def leave_request(interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للإدارة فقط.",
            ephemeral=True
        )

    await interaction.response.send_modal(
        RequestModal("leave")
    )


@bot.tree.command(name="طلب_استقالة", description="تقديم طلب استقالة")
async def resignation_request(interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للإدارة فقط.",
            ephemeral=True
        )

    await interaction.response.send_modal(
        RequestModal("resignation")
    )


# =====================================
# التنبيهات الإدارية
# =====================================

@bot.tree.command(name="ارسال_تنبيه", description="إرسال تنبيه إداري لعضو")
@app_commands.describe(
    العضو="العضو الذي تريد تنبيهه",
    الرسالة="نص التنبيه"
)
async def send_notification(
    interaction,
    العضو: discord.Member,
    الرسالة: str
):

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
    """, (
        العضو.id,
        interaction.user.id,
        الرسالة
    ))

    conn.commit()

    await send_dm(
        العضو,
        f"📢 **تنبيه إداري**\n\n{الرسالة}\n\n"
        f"تم الإرسال بواسطة: {interaction.user}"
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
async def add_admin_record(
    interaction,
    العضو: discord.Member,
    نوع_الإجراء: str,
    السبب: str
):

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
        f"الإجراء: {نوع_الإجراء}\n"
        f"السبب: {السبب}",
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

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


# =====================================
# تشغيل البوت
# =====================================

bot.run(TOKEN)
