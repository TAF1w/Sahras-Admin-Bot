import os
import io
import sqlite3
import discord
import imagehash

from PIL import Image
from dotenv import load_dotenv
from discord import app_commands
from discord.ext import commands

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID", "0"))

# الإعدادات
COMMAND_CHANNEL_ID = 1576511144695431178
PROMOTION_CHANNEL_ID = 1575282133310767275

ADMIN_ROLE_ID = 1475642432413761791

# رتبة المراجعين الوحيدة
REVIEWER_ROLE_IDS = [
    1475237583582793780
]

DB = "achievements.sqlite3"

if not TOKEN:
    raise RuntimeError("لم يتم العثور على DISCORD_TOKEN")


# قاعدة البيانات
conn = sqlite3.connect(DB)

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

conn.commit()


def has_role(member, role_ids):
    return any(role.id in role_ids for role in member.roles)


def is_admin(member):
    return has_role(member, [ADMIN_ROLE_ID])


def is_reviewer(member):
    return has_role(member, REVIEWER_ROLE_IDS)


def in_command_channel(interaction):
    return interaction.channel_id == COMMAND_CHANNEL_ID


def get_points(user_id):
    result = conn.execute(
        """
        SELECT COALESCE(SUM(points), 0)
        FROM achievements
        WHERE user_id = ? AND status = 'accepted'
        """,
        (user_id,)
    ).fetchone()

    return result[0]


def get_achievements_count(user_id):
    result = conn.execute(
        """
        SELECT COUNT(*)
        FROM achievements
        WHERE user_id = ? AND status = 'accepted'
        """,
        (user_id,)
    ).fetchone()

    return result[0]


# البوت
intents = discord.Intents.default()
intents.members = True


class AchievementBot(commands.Bot):
    async def setup_hook(self):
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


# نافذة كتابة وصف الإنجاز
class AchievementDescriptionModal(discord.ui.Modal):

    def __init__(self, attachment, user):
        super().__init__(title="تقديم إنجاز جديد")

        self.attachment = attachment
        self.user = user

        self.description = discord.ui.TextInput(
            label="وش الإنجاز اللي سويته؟",
            placeholder="اكتب شرح الإنجاز هنا...",
            style=discord.TextStyle.paragraph,
            min_length=3,
            max_length=1000,
            required=True
        )

        self.add_item(self.description)

    async def on_submit(self, interaction: discord.Interaction):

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

        duplicate = conn.execute(
            """
            SELECT id FROM achievements
            WHERE image_hash = ?
            """,
            (image_hash,)
        ).fetchone()

        if duplicate:
            return await interaction.followup.send(
                "هذه الصورة سبق استخدامها في طلب إنجاز.",
                ephemeral=True
            )

        description = self.description.value

        cursor = conn.execute(
            """
            INSERT INTO achievements
            (user_id, description, image_url, image_hash, status)
            VALUES (?, ?, ?, ?, 'pending')
            """,
            (
                interaction.user.id,
                description,
                self.attachment.url,
                image_hash
            )
        )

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
            value=description,
            inline=False
        )

        embed.add_field(
            name="رقم الطلب",
            value=str(achievement_id),
            inline=True
        )

        embed.set_image(url=self.attachment.url)

        channel = bot.get_channel(COMMAND_CHANNEL_ID)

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
            "تم إرسال إنجازك للمراجعة، انتظر قرار الإدارة.",
            ephemeral=True
        )


# نافذة تحديد النقاط عند القبول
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

    async def on_submit(self, interaction: discord.Interaction):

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

        result = conn.execute(
            """
            SELECT user_id, status
            FROM achievements
            WHERE id = ?
            """,
            (self.achievement_id,)
        ).fetchone()

        if not result:
            return await interaction.response.send_message(
                "طلب الإنجاز غير موجود.",
                ephemeral=True
            )

        user_id, status = result

        if status != "pending":
            return await interaction.response.send_message(
                "تمت مراجعة هذا الطلب مسبقًا.",
                ephemeral=True
            )

        conn.execute(
            """
            UPDATE achievements
            SET status = 'accepted',
                points = ?,
                reviewer_id = ?
            WHERE id = ?
            """,
            (points, interaction.user.id, self.achievement_id)
        )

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

        member = interaction.guild.get_member(user_id)

        if member:
            try:
                await member.send(
                    f"تم قبول إنجازك!\n"
                    f"النقاط المضافة: **{points}**"
                )
            except discord.Forbidden:
                pass


# أزرار المراجعة
class ReviewView(discord.ui.View):

    def __init__(self, achievement_id):
        super().__init__(timeout=None)
        self.achievement_id = achievement_id

    @discord.ui.button(
        label="قبول الإنجاز",
        style=discord.ButtonStyle.success,
        emoji="✅"
    )
    async def accept(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not is_reviewer(interaction.user):
            return await interaction.response.send_message(
                "ما عندك صلاحية مراجعة الإنجازات.",
                ephemeral=True
            )

        result = conn.execute(
            """
            SELECT status FROM achievements
            WHERE id = ?
            """,
            (self.achievement_id,)
        ).fetchone()

        if not result or result[0] != "pending":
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
    async def reject(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not is_reviewer(interaction.user):
            return await interaction.response.send_message(
                "ما عندك صلاحية مراجعة الإنجازات.",
                ephemeral=True
            )

        result = conn.execute(
            """
            SELECT user_id, status
            FROM achievements
            WHERE id = ?
            """,
            (self.achievement_id,)
        ).fetchone()

        if not result or result[1] != "pending":
            return await interaction.response.send_message(
                "تمت مراجعة هذا الطلب مسبقًا.",
                ephemeral=True
            )

        user_id = result[0]

        conn.execute(
            """
            UPDATE achievements
            SET status = 'rejected',
                reviewer_id = ?
            WHERE id = ?
            """,
            (interaction.user.id, self.achievement_id)
        )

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

        member = interaction.guild.get_member(user_id)

        if member:
            try:
                await member.send(
                    "نعتذر، تم رفض طلب الإنجاز الخاص بك."
                )
            except discord.Forbidden:
                pass


# تقديم إنجاز
@bot.tree.command(
    name="انجاز",
    description="تقديم إنجاز جديد للإدارة"
)
@app_commands.describe(
    الصورة="ارفع صورة الإنجاز"
)
async def achievement(
    interaction: discord.Interaction,
    الصورة: discord.Attachment
):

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
        AchievementDescriptionModal(
            الصورة,
            interaction.user
        )
    )


# إنجازاتي - الإدارة فقط
@bot.tree.command(
    name="انجازاتي",
    description="عرض إنجازاتك ونقاطك"
)
async def my_achievements(interaction: discord.Interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر مخصص للإدارة فقط.",
            ephemeral=True
        )

    points = get_points(interaction.user.id)
    count = get_achievements_count(interaction.user.id)

    embed = discord.Embed(
        title="إنجازاتي",
        color=discord.Color.blue()
    )

    embed.add_field(
        name="الإداري",
        value=interaction.user.mention,
        inline=False
    )

    embed.add_field(
        name="عدد الإنجازات المقبولة",
        value=str(count),
        inline=True
    )

    embed.add_field(
        name="مجموع النقاط",
        value=str(points),
        inline=True
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


# التوب - الإدارة فقط
@bot.tree.command(
    name="توب",
    description="عرض أفضل الإداريين بالإنجازات"
)
async def leaderboard(interaction: discord.Interaction):

    if not is_admin(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر مخصص للإدارة فقط.",
            ephemeral=True
        )

    rows = conn.execute(
        """
        SELECT user_id, SUM(points) AS total
        FROM achievements
        WHERE status = 'accepted'
        GROUP BY user_id
        ORDER BY total DESC
        LIMIT 10
        """
    ).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "ما فيه إنجازات مقبولة حتى الآن."
        )

    description = ""

    for index, (user_id, points) in enumerate(rows, start=1):
        member = interaction.guild.get_member(user_id)

        name = member.mention if member else f"<@{user_id}>"

        description += (
            f"**{index}.** {name}\n"
            f"النقاط: **{points}**\n\n"
        )

    embed = discord.Embed(
        title="🏆 توب الإنجازات",
        description=description,
        color=discord.Color.gold()
    )

    await interaction.response.send_message(embed=embed)


# إضافة نقاط يدوية - المراجعون فقط
@bot.tree.command(
    name="اضافة_انجاز",
    description="إضافة نقاط لإنجاز إداري يدويًا"
)
@app_commands.describe(
    العضو="الإداري",
    النقاط="عدد النقاط",
    السبب="سبب إضافة الإنجاز"
)
async def add_achievement(
    interaction: discord.Interaction,
    العضو: discord.Member,
    النقاط: app_commands.Range[int, 1, 100000],
    السبب: str
):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    conn.execute(
        """
        INSERT INTO achievements
        (user_id, description, image_url, image_hash, points, status, reviewer_id)
        VALUES (?, ?, '', ?, ?, 'accepted', ?)
        """,
        (
            العضو.id,
            السبب,
            f"manual-{interaction.id}",
            النقاط,
            interaction.user.id
        )
    )

    conn.commit()

    await interaction.response.send_message(
        f"تمت إضافة **{النقاط}** نقطة إلى {العضو.mention}.\n"
        f"السبب: {السبب}"
    )


# تصفير إنجازات إداري واحد
@bot.tree.command(
    name="تصفير_انجازات_اداري",
    description="تصفير إنجازات إداري محدد"
)
@app_commands.describe(
    العضو="الإداري المطلوب تصفير إنجازاته"
)
async def reset_member(
    interaction: discord.Interaction,
    العضو: discord.Member
):

    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر للمراجعين فقط.",
            ephemeral=True
        )

    conn.execute(
        """
        DELETE FROM achievements
        WHERE user_id = ?
        """,
        (العضو.id,)
    )

    conn.commit()

    await interaction.response.send_message(
        f"تم تصفير إنجازات {العضو.mention}."
    )


# تصفير جميع إنجازات الإدارة
@bot.tree.command(
    name="تصفير_انجازات_الاداره",
    description="تصفير جميع إنجازات الإدارة"
)
async def reset_all(interaction: discord.Interaction):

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


# ==================================
# نظام الترقيات
# ==================================

@bot.tree.command(
    name="ترقية",
    description="ترقية إداري وتوثيق سبب الترقية"
)
@app_commands.describe(
    الإداري="حدد الإداري الذي تريد ترقيته",
    الرتبة_الجديدة="حدد الرتبة الجديدة",
    السبب="اكتب سبب الترقية"
)
async def promote(
    interaction: discord.Interaction,
    الإداري: discord.Member,
    الرتبة_الجديدة: discord.Role,
    السبب: str
):

    # صلاحية المراجعين فقط
    if not is_reviewer(interaction.user):
        return await interaction.response.send_message(
            "هذا الأمر مخصص للمراجعين فقط.",
            ephemeral=True
        )

    if interaction.guild is None:
        return await interaction.response.send_message(
            "لا يمكن استخدام الأمر خارج السيرفر.",
            ephemeral=True
        )

    # منع اختيار رتبة غير صالحة
    if الرتبة_الجديدة.is_default() or الرتبة_الجديدة.managed:
        return await interaction.response.send_message(
            "لا يمكن ترقية الإداري إلى هذه الرتبة.",
            ephemeral=True
        )

    bot_member = interaction.guild.me

    if bot_member is None:
        return await interaction.response.send_message(
            "تعذر التحقق من صلاحيات البوت.",
            ephemeral=True
        )

    if not bot_member.guild_permissions.manage_roles:
        return await interaction.response.send_message(
            "البوت لا يملك صلاحية إدارة الرتب.",
            ephemeral=True
        )

    # التأكد أن البوت يستطيع منح الرتبة
    if الرتبة_الجديدة >= bot_member.top_role:
        return await interaction.response.send_message(
            "رتبة البوت أقل من الرتبة المحددة، ارفع رتبة البوت.",
            ephemeral=True
        )

    if الإداري.top_role >= bot_member.top_role:
        return await interaction.response.send_message(
            "لا يستطيع البوت تعديل رتب هذا الإداري بسبب ترتيب الرتب.",
            ephemeral=True
        )

    if الرتبة_الجديدة in الإداري.roles:
        return await interaction.response.send_message(
            "الإداري يمتلك هذه الرتبة بالفعل.",
            ephemeral=True
        )

    if len(السبب) < 3 or len(السبب) > 1000:
        return await interaction.response.send_message(
            "يجب أن يكون سبب الترقية بين 3 و1000 حرف.",
            ephemeral=True
        )

    await interaction.response.defer(ephemeral=True)

    old_role = الإداري.top_role

    try:
        await الإداري.add_roles(
            الرتبة_الجديدة,
            reason=f"ترقية بواسطة {interaction.user}"
        )

    except discord.Forbidden:
        return await interaction.followup.send(
            "تعذر منح الرتبة. تأكد من ترتيب الرتب وصلاحيات البوت.",
            ephemeral=True
        )

    except discord.HTTPException:
        return await interaction.followup.send(
            "حدث خطأ أثناء تنفيذ الترقية.",
            ephemeral=True
        )

    # حفظ الترقية في قاعدة البيانات
    conn.execute(
        """
        INSERT INTO promotions
        (user_id, reviewer_id, old_role, new_role, reason)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            الإداري.id,
            interaction.user.id,
            old_role.name,
            الرتبة_الجديدة.name,
            السبب
        )
    )

    conn.commit()

    # نموذج الترقية
    embed = discord.Embed(
        title="🎉 إشعار ترقية إدارية",
        description="تمت ترقية أحد أعضاء الإدارة بنجاح.",
        color=discord.Color.green()
    )

    embed.add_field(
        name="الإداري",
        value=الإداري.mention,
        inline=False
    )

    embed.add_field(
        name="الرتبة السابقة",
        value=old_role.mention,
        inline=True
    )

    embed.add_field(
        name="الرتبة الجديدة",
        value=الرتبة_الجديدة.mention,
        inline=True
    )

    embed.add_field(
        name="سبب الترقية",
        value=السبب,
        inline=False
    )

    embed.add_field(
        name="المراجع المسؤول",
        value=interaction.user.mention,
        inline=False
    )

    embed.add_field(
        name="حالة الترقية",
        value="تمت الترقية بنجاح ✅",
        inline=False
    )

    embed.set_footer(
        text="منتدى الصحاري | السجل الإداري"
    )

    # إرسال النموذج إلى روم الترقيات
    channel = bot.get_channel(PROMOTION_CHANNEL_ID)

    if channel is None:
        try:
            channel = await bot.fetch_channel(
                PROMOTION_CHANNEL_ID
            )
        except discord.HTTPException:
            channel = None

    if channel:
        await channel.send(embed=embed)

    # إشعار الإداري
    try:
        await الإداري.send(
            f"🎉 مبروك! تمت ترقيتك.\n"
            f"الرتبة الجديدة: **{الرتبة_الجديدة.name}**\n"
            f"سبب الترقية: {السبب}"
        )
    except discord.Forbidden:
        pass

    await interaction.followup.send(
        f"تمت ترقية {الإداري.mention} بنجاح إلى {الرتبة_الجديدة.mention}.\n"
        f"تم إرسال نموذج الترقية إلى روم الترقيات.",
        ephemeral=True
    )


bot.run(TOKEN)
