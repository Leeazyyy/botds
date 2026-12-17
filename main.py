import asyncio
import os
import re
import time
from urllib.parse import quote

import aiohttp
import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
STEAM_API_KEY = os.getenv("STEAM_API_KEY")
RUST_APPID = 252490

# ================= НАСТРОЙКИ (ЗАМЕНИ НА СВОИ ID) =================
# ID категории, где будут создаваться чаты рассмотрения
CATEGORY_ID = 1550210771651399813 

# ID ролей, которые видят заявки и могут нажимать кнопки
# Пример: [111111111111111111, 222222222222222222]
STAFF_ROLE_IDS = [1550210768140505210, 1550210768140505209, 1550210768140505208]

# ID канала ticket-log, куда попадают архивы заявок
LOG_CHANNEL_ID = 1550210769969225841

# ID роли, которая выдаётся при принятии заявки
ACCEPT_ROLE_ID = 1550210768086245491

# ID роли, которая забирается при принятии заявки (0 = ничего не забирать)
REMOVE_ROLE_ID = 1550210768086245490
# ===================================================================

TOPIC_PREFIX = "applicant:"


def is_staff(member: discord.Member) -> bool:
    if member.guild_permissions.administrator:
        return True
    return any(role.id in STAFF_ROLE_IDS for role in member.roles)


def get_applicant_id(channel) -> int | None:
    topic = channel.topic or ""
    if topic.startswith(TOPIC_PREFIX):
        return int(topic.replace(TOPIC_PREFIX, ""))
    return None


def set_status(embed: discord.Embed, text: str, color: discord.Color):
    embed.color = color
    for i, field in enumerate(embed.fields):
        if field.name == "Статус":
            embed.set_field_at(i, name="Статус", value=text, inline=False)


async def send_log(guild: discord.Guild, embed: discord.Embed):
    log_channel = guild.get_channel(LOG_CHANNEL_ID)
    if log_channel is None:
        print("ВНИМАНИЕ: канал ticket-log не найден, проверь LOG_CHANNEL_ID")
        return
    await log_channel.send(embed=embed)


async def dm_user(client: discord.Client, user_id: int, text: str):
    try:
        user = await client.fetch_user(user_id)
        await user.send(text)
    except discord.HTTPException:
        pass


# ---------- Карточка игрока из Steam ----------
def extract_steam_ref(text: str):
    text = text.strip()
    m = re.search(r"steamcommunity\.com/profiles/(\d{17})", text)
    if m:
        return ("id", m.group(1))
    m = re.search(r"steamcommunity\.com/id/([^/\s?#]+)", text)
    if m:
        return ("vanity", m.group(1))
    if re.fullmatch(r"\d{17}", text):
        return ("id", text)
    return None


async def steam_get(session: aiohttp.ClientSession, path: str, **params):
    params["key"] = STEAM_API_KEY
    async with session.get(
        f"https://api.steampowered.com/{path}",
        params=params,
        timeout=aiohttp.ClientTimeout(total=10),
    ) as resp:
        resp.raise_for_status()
        return await resp.json()


async def build_steam_card(steam_input: str):
    """Возвращает (embed, view, None) или (None, None, текст_ошибки)."""
    if not STEAM_API_KEY:
        return None, None, "Не указан STEAM_API_KEY в файле .env."

    ref = extract_steam_ref(steam_input)
    if ref is None:
        return None, None, "Не удалось распознать ссылку на Steam-аккаунт."

    async with aiohttp.ClientSession() as session:
        kind, value = ref
        if kind == "vanity":
            data = await steam_get(
                session, "ISteamUser/ResolveVanityURL/v1/", vanityurl=value
            )
            if data["response"].get("success") != 1:
                return None, None, "Аккаунт по этой ссылке не найден."
            steam_id = data["response"]["steamid"]
        else:
            steam_id = value

        summary = await steam_get(
            session, "ISteamUser/GetPlayerSummaries/v2/", steamids=steam_id
        )
        players = summary["response"]["players"]
        if not players:
            return None, None, "Аккаунт с таким SteamID не найден."
        p = players[0]

        bans_data = await steam_get(
            session, "ISteamUser/GetPlayerBans/v1/", steamids=steam_id
        )
        b = bans_data["players"][0] if bans_data.get("players") else {}

        rust_game = None
        try:
            games_data = await steam_get(
                session, "IPlayerService/GetOwnedGames/v1/",
                steamid=steam_id, include_played_free_games=1,
            )
            for g in games_data.get("response", {}).get("games", []):
                if g.get("appid") == RUST_APPID:
                    rust_game = g
                    break
        except Exception:
            pass

    is_public = p.get("communityvisibilitystate") == 3
    name = p.get("personaname", "Неизвестно")
    profile_url = p.get("profileurl", f"https://steamcommunity.com/profiles/{steam_id}")

    # Баны
    vac = b.get("NumberOfVACBans", 0)
    game_bans = b.get("NumberOfGameBans", 0)
    community_ban = b.get("CommunityBanned", False)
    economy_ban = b.get("EconomyBan", "none")
    days = b.get("DaysSinceLastBan", 0)
    has_bans = bool(vac or game_bans or community_ban)

    if has_bans:
        color = discord.Color.red()
    elif is_public:
        color = discord.Color.green()
    else:
        color = discord.Color.orange()

    embed = discord.Embed(
        title=f"Steam: {name}", url=profile_url, color=color
    )
    if p.get("avatarfull"):
        embed.set_thumbnail(url=p["avatarfull"])

    embed.add_field(
        name="Профиль",
        value="🟢 Открытый" if is_public else "🔒 Закрытый",
        inline=True,
    )
    embed.add_field(name="SteamID", value=steam_id, inline=True)
    if p.get("loccountrycode"):
        embed.add_field(name="Страна", value=p["loccountrycode"], inline=True)

    created = p.get("timecreated")
    if created:
        age_note = ""
        if time.time() - created < 30 * 86400:
            age_note = "\n⚠️ Аккаунту меньше 30 дней"
        embed.add_field(
            name="Аккаунт создан",
            value=f"<t:{created}:D> (<t:{created}:R>){age_note}",
            inline=False,
        )
    else:
        embed.add_field(name="Аккаунт создан", value="Скрыто", inline=False)

    # Часы в Rust
    if rust_game:
        hours = rust_game.get("playtime_forever", 0) // 60
        recent = rust_game.get("playtime_2weeks", 0) // 60
        rust_text = f"**{hours} ч** (за 2 недели: {recent} ч)"
    elif is_public:
        rust_text = "Не видно: игры скрыты или Rust нет в библиотеке"
    else:
        rust_text = "Не видно: профиль закрыт"
    embed.add_field(name="Часы в Rust", value=rust_text, inline=False)

    ban_lines = [
        f"VAC: {'❌ ' + str(vac) if vac else '✅ нет'}",
        f"Игровые баны: {'❌ ' + str(game_bans) if game_bans else '✅ нет'}",
        f"Бан сообщества: {'❌ да' if community_ban else '✅ нет'}",
        f"Бан торговли: {'❌ ' + economy_ban if economy_ban != 'none' else '✅ нет'}",
    ]
    if has_bans:
        ban_lines.append(f"Последний бан: {days} дн. назад")
    embed.add_field(name="Баны", value="\n".join(ban_lines), inline=False)

    # Кнопки-ссылки
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Профиль Steam", url=profile_url))
    view.add_item(discord.ui.Button(
        label="Поиск в BattleMetrics",
        url="https://www.battlemetrics.com/players?filter%5Bsearch%5D=" + quote(name),
    ))
    return embed, view, None


# ---------- Форма (всплывающее окно) ----------
class ApplicationModal(discord.ui.Modal, title="Подать заявку"):
    name_age = discord.ui.TextInput(
        label="Имя + Возраст", placeholder="Данил, 18", max_length=100
    )
    role_hours = discord.ui.TextInput(
        label="Роль + Часы", placeholder="комбат, 9к", max_length=100
    )
    source = discord.ui.TextInput(
        label="Откуда у нас узнали?", max_length=200
    )
    friends = discord.ui.TextInput(
        label="Есть ли знакомые в клане?", max_length=200
    )
    steam = discord.ui.TextInput(
        label="Ссылка на стим аккаунт (открытый)",
        placeholder="https://",
        max_length=200,
    )

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        category = guild.get_channel(CATEGORY_ID)
        if not isinstance(category, discord.CategoryChannel):
            await interaction.response.send_message(
                "Ошибка настройки: категория не найдена. Сообщи администрации.",
                ephemeral=True,
            )
            return

        # Не даём подать вторую заявку, пока открыта первая
        topic = f"{TOPIC_PREFIX}{interaction.user.id}"
        for ch in category.text_channels:
            if ch.topic == topic:
                await interaction.response.send_message(
                    f"У тебя уже есть открытая заявка: {ch.mention}",
                    ephemeral=True,
                )
                return

        # Создание канала может занять время, поэтому отвечаем заранее
        await interaction.response.defer(ephemeral=True)

        staff_roles = [guild.get_role(r) for r in STAFF_ROLE_IDS]
        staff_roles = [r for r in staff_roles if r is not None]

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True,
                manage_channels=True, embed_links=True,
            ),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            ),
        }
        for role in staff_roles:
            overwrites[role] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            )

        channel = await guild.create_text_channel(
            name=f"заявление-{interaction.user.name}",
            category=category,
            overwrites=overwrites,
            topic=topic,
        )

        embed = discord.Embed(title="Заявление", color=discord.Color.teal())
        embed.add_field(name="Имя + Возраст", value=self.name_age.value, inline=False)
        embed.add_field(name="Роль + Часы", value=self.role_hours.value, inline=False)
        embed.add_field(name="Откуда у нас узнали?", value=self.source.value, inline=False)
        embed.add_field(name="Есть ли знакомые в клане?", value=self.friends.value, inline=False)
        embed.add_field(name="Ссылка на стим аккаунт", value=self.steam.value, inline=False)
        embed.add_field(name="Пользователь", value=interaction.user.mention, inline=True)
        embed.add_field(name="ID", value=str(interaction.user.id), inline=True)
        embed.add_field(name="Статус", value="🕓 Ожидает рассмотрения", inline=False)
        embed.set_thumbnail(url=interaction.user.display_avatar.url)
        embed.timestamp = discord.utils.utcnow()

        pings = " ".join(r.mention for r in staff_roles)
        await channel.send(
            content=pings,
            embed=embed,
            view=ReviewView(),
            allowed_mentions=discord.AllowedMentions(roles=True),
        )

        await interaction.followup.send(
            f"Заявка отправлена! Чат рассмотрения: {channel.mention}",
            ephemeral=True,
        )

        # Карточка игрока из Steam
        try:
            card, card_view, error = await build_steam_card(self.steam.value)
        except Exception as e:
            card, card_view, error = None, None, f"Ошибка при запросе к Steam: {e}"

        if card:
            await channel.send(embed=card, view=card_view)
        else:
            await channel.send(f"⚠️ Не удалось собрать данные из Steam: {error}")


# ---------- Кнопка под сообщением ----------
class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Подать заявку",
        style=discord.ButtonStyle.danger,
        custom_id="apply_button",
    )
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ApplicationModal())


# ---------- Выбор голосового канала для обзвона ----------
class VoiceSelectView(discord.ui.View):
    def __init__(self, ticket_message: discord.Message, applicant_id: int | None):
        super().__init__(timeout=120)
        self.ticket_message = ticket_message
        self.applicant_id = applicant_id

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.voice, discord.ChannelType.stage_voice],
        placeholder="Выбери голосовой канал для обзвона",
        min_values=1,
        max_values=1,
    )
    async def pick_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        voice = select.values[0]

        embed = self.ticket_message.embeds[0]
        set_status(
            embed,
            f"📞 Вызван на обзвон ({interaction.user.mention}) → {voice.mention}",
            discord.Color.blue(),
        )
        await self.ticket_message.edit(embed=embed)
        await interaction.response.edit_message(content="Готово, заявитель вызван ✅", view=None)

        mention = f"<@{self.applicant_id}>" if self.applicant_id else ""
        await self.ticket_message.channel.send(
            f"{mention} тебя вызывают на обзвон. Зайди в голосовой канал {voice.mention}"
        )
        if self.applicant_id:
            link = f"https://discord.com/channels/{interaction.guild.id}/{voice.id}"
            await dm_user(
                interaction.client, self.applicant_id,
                f"Тебя вызывают на обзвон по заявке в клан. Зайди сюда: {link}",
            )


# ---------- Окно с причиной отказа ----------
class DeclineModal(discord.ui.Modal, title="Отклонить заявку"):
    reason = discord.ui.TextInput(
        label="Причина отказа",
        style=discord.TextStyle.paragraph,
        placeholder="Напиши, почему заявка отклонена",
        max_length=500,
    )

    def __init__(self, embed: discord.Embed, applicant_id: int | None):
        super().__init__()
        self.embed = embed
        self.applicant_id = applicant_id

    async def on_submit(self, interaction: discord.Interaction):
        set_status(
            self.embed, f"❌ Отклонён ({interaction.user.mention})", discord.Color.red()
        )
        self.embed.add_field(name="Причина отказа", value=self.reason.value, inline=False)

        await interaction.response.send_message(
            "Заявка отклонена, отправляю в ticket-log и удаляю чат...", ephemeral=True
        )

        # Архив в ticket-log
        await send_log(interaction.guild, self.embed)

        # Сообщение заявителю в ЛС
        if self.applicant_id:
            await dm_user(
                interaction.client, self.applicant_id,
                f"К сожалению, твоя заявка в клан отклонена.\nПричина: {self.reason.value}",
            )

        # Удаляем чат
        await interaction.channel.delete(reason="Заявка отклонена")


# ---------- Кнопки внутри чата рассмотрения ----------
class ReviewView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _staff_only(self, interaction: discord.Interaction) -> bool:
        if not is_staff(interaction.user):
            await interaction.response.send_message(
                "У тебя нет прав нажимать эти кнопки.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Принять", style=discord.ButtonStyle.success, custom_id="review_accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._staff_only(interaction):
            return
        applicant_id = get_applicant_id(interaction.channel)

        embed = interaction.message.embeds[0]
        set_status(embed, f"✅ Принят ({interaction.user.mention})", discord.Color.green())

        view = ReviewView()
        for child in view.children:
            child.disabled = True
        await interaction.response.edit_message(embed=embed, view=view)

        # Выдача роли
        role_note = ""
        role = interaction.guild.get_role(ACCEPT_ROLE_ID)
        remove_role = interaction.guild.get_role(REMOVE_ROLE_ID)
        if applicant_id and role:
            try:
                member = await interaction.guild.fetch_member(applicant_id)
                await member.add_roles(role, reason="Заявка принята")
                role_note = f"\nВыдана роль {role.mention}."
                if remove_role and remove_role in member.roles:
                    await member.remove_roles(remove_role, reason="Заявка принята")
                    role_note += f"\nЗабрана роль {remove_role.mention}."
            except discord.NotFound:
                role_note = "\n⚠️ Не удалось выдать роль: пользователь уже не на сервере."
            except discord.Forbidden:
                role_note = "\n⚠️ Не удалось выдать роль: роль бота ниже выдаваемой роли или нет прав."
        else:
            role_note = "\n⚠️ Роль не выдана: проверь ACCEPT_ROLE_ID."

        mention = f"<@{applicant_id}>" if applicant_id else ""
        await interaction.channel.send(
            f"{mention} твоя заявка **принята**! 🎉{role_note}",
            allowed_mentions=discord.AllowedMentions(users=True, roles=False),
        )
        if applicant_id:
            await dm_user(interaction.client, applicant_id, "Твоя заявка в клан принята! 🎉")

        # Архив в ticket-log
        await send_log(interaction.guild, embed)

        # Закрываем чат через 30 секунд
        await interaction.channel.send("Этот чат будет удалён через 30 секунд.")
        await asyncio.sleep(30)
        try:
            await interaction.channel.delete(reason="Заявка принята")
        except discord.NotFound:
            pass

    @discord.ui.button(label="Взять на рассмотрение", style=discord.ButtonStyle.primary, custom_id="review_take")
    async def take(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._staff_only(interaction):
            return
        applicant_id = get_applicant_id(interaction.channel)

        embed = interaction.message.embeds[0]
        set_status(embed, f"👀 На рассмотрении ({interaction.user.mention})", discord.Color.gold())
        await interaction.response.edit_message(embed=embed, view=self)

        mention = f"<@{applicant_id}>" if applicant_id else ""
        await interaction.channel.send(f"{mention} твоя заявка взята **на рассмотрение**.")
        if applicant_id:
            await dm_user(interaction.client, applicant_id, "Твоя заявка в клан взята на рассмотрение.")

    @discord.ui.button(label="Вызвать на обзвон", style=discord.ButtonStyle.primary, custom_id="review_call")
    async def call(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._staff_only(interaction):
            return
        applicant_id = get_applicant_id(interaction.channel)
        await interaction.response.send_message(
            "Выбери голосовой канал для обзвона:",
            view=VoiceSelectView(interaction.message, applicant_id),
            ephemeral=True,
        )

    @discord.ui.button(label="Отклонить", style=discord.ButtonStyle.danger, custom_id="review_decline")
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._staff_only(interaction):
            return
        applicant_id = get_applicant_id(interaction.channel)
        await interaction.response.send_modal(
            DeclineModal(interaction.message.embeds[0], applicant_id)
        )

# ---------- Сам бот ----------
class MyBot(commands.Bot):
    async def setup_hook(self):
        # Чтобы кнопки работали и после перезапуска бота
        self.add_view(PanelView())
        self.add_view(ReviewView())


intents = discord.Intents.default()
intents.message_content = True
bot = MyBot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    print(f"Бот запущен как {bot.user}")


@bot.command()
@commands.has_permissions(administrator=True)
async def panel(ctx, *, text: str):
    """!panel Текст сообщения. Отправляет сообщение с кнопкой «Подать заявку»."""
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass
    embed = discord.Embed(
        title="Заявка в клан",
        description=text.replace("\\n", "\n"),
        color=discord.Color.red(),
    )
    await ctx.send(embed=embed, view=PanelView())


bot.run(TOKEN)