import asyncio
import os
import random
import re
import shutil
import socket
import time
from dataclasses import dataclass
from typing import Optional

import discord
import yt_dlp
from discord import app_commands
from dotenv import load_dotenv


load_dotenv()

FFMPEG_BEFORE_OPTIONS = (
    "-reconnect 1 -reconnect_streamed 1 "
    "-reconnect_delay_max 5 -thread_queue_size 4096"
)
FFMPEG_OPTIONS = "-vn -loglevel warning -af aresample=async=1:first_pts=0"


def find_ffmpeg() -> str:
    """Find FFmpeg even when VS Code has not refreshed the user PATH yet."""
    from_path = shutil.which("ffmpeg")
    if from_path:
        return from_path

    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        winget_link = os.path.join(
            local_app_data, "Microsoft", "WinGet", "Links", "ffmpeg.exe"
        )
        if os.path.isfile(winget_link):
            return winget_link

    return "ffmpeg"


FFMPEG_EXECUTABLE = find_ffmpeg()

YTDL_OPTIONS = {
    "format": "bestaudio/best",
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch1",
    "noplaylist": True,
    "extract_flat": False,
    "skip_download": True,
}


class QuietYTDLLogger:
    def debug(self, message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        pass

    def error(self, message: str) -> None:
        pass


YTDL_OPTIONS["logger"] = QuietYTDLLogger()


def title_matches(query: str, title: str) -> bool:
    ignored = {"slowed", "ultra", "super", "reverb", "remix", "speed", "up"}
    query_words = {
        word for word in re.findall(r"[\w]+", query.casefold()) if word not in ignored
    }
    title_words = set(re.findall(r"[\w]+", title.casefold()))
    # Require every meaningful query word (artist/title) to occur in the result.
    return bool(query_words) and query_words.issubset(title_words)


@dataclass
class Track:
    title: str
    page_url: str
    duration: Optional[int]
    requested_by: str
    uploader: str = "Неизвестный исполнитель"
    thumbnail: Optional[str] = None


def format_duration(seconds: Optional[int]) -> str:
    if not seconds:
        return "неизвестно"
    seconds = int(seconds)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def track_embed(track: Track, status: str = "Сейчас играет") -> discord.Embed:
    embed = discord.Embed(
        title=f"🎵 {status}",
        description=f"**[{track.title}]({track.page_url})**",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Исполнитель", value=track.uploader, inline=True)
    embed.add_field(name="Длительность", value=format_duration(track.duration), inline=True)
    embed.add_field(name="Добавил", value=track.requested_by, inline=True)
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    embed.set_footer(text="Источник: SoundCloud • Используйте кнопки ниже")
    return embed


def search_soundcloud_sync(query: str, limit: int = 10) -> list[dict]:
    options = {
        **YTDL_OPTIONS,
        "extract_flat": True,
        "playlistend": limit,
    }
    with yt_dlp.YoutubeDL(options) as ytdl:
        result = ytdl.extract_info(f"scsearch{limit}:{query}", download=False)
    return [item for item in result.get("entries", []) if item]


async def search_soundcloud(query: str, limit: int = 10) -> list[dict]:
    return await asyncio.to_thread(search_soundcloud_sync, query, limit)


async def extract_track(query: str, requested_by: str) -> Track:
    def extract() -> dict:
        with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ytdl:
            if query.startswith(("http://", "https://")):
                return ytdl.extract_info(query, download=False)

        # SoundCloud has DRM-protected results mixed with freely playable ones.
        # Search several candidates and select the first stream yt-dlp can access.
        entries = search_soundcloud_sync(query, 10)
        matching_entries = [
            entry for entry in entries if title_matches(query, entry.get("title") or "")
        ]
        for entry in matching_entries:
            try:
                with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ytdl:
                    return ytdl.extract_info(entry["url"], download=False)
            except yt_dlp.utils.DownloadError:
                continue
        raise ValueError(
            "В SoundCloud не найдено подходящей доступной версии без DRM. "
            "Попробуйте другое название или вставьте прямую ссылку SoundCloud."
        )

    info = await asyncio.to_thread(extract)
    return Track(
        title=info.get("title") or "Без названия",
        page_url=info.get("webpage_url") or info.get("original_url") or query,
        duration=info.get("duration"),
        requested_by=requested_by,
        uploader=info.get("uploader") or info.get("artist") or "Неизвестный исполнитель",
        thumbnail=info.get("thumbnail"),
    )


async def get_stream_data(page_url: str) -> tuple[str, dict[str, str]]:
    def extract() -> tuple[str, dict[str, str]]:
        with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ytdl:
            info = ytdl.extract_info(page_url, download=False)
            headers = {
                str(key): str(value)
                for key, value in (info.get("http_headers") or {}).items()
            }
            return info["url"], headers

    return await asyncio.to_thread(extract)


def ffmpeg_header_options(headers: dict[str, str]) -> str:
    options = [FFMPEG_BEFORE_OPTIONS]
    user_agent = headers.get("User-Agent")
    referer = headers.get("Referer")
    if user_agent:
        options.append(f'-user_agent "{user_agent}"')
    if referer:
        options.append(f'-referer "{referer}"')
    return " ".join(options)


class GuildPlayer:
    def __init__(self, bot: "MusicBot", guild_id: int):
        self.bot = bot
        self.guild_id = guild_id
        self.queue: asyncio.Queue[Track] = asyncio.Queue()
        self.current: Optional[Track] = None
        self.text_channel: Optional[discord.abc.Messageable] = None
        self.next_track = asyncio.Event()
        self.control_message: Optional[discord.Message] = None
        self.repeat_mode = "off"
        self.skip_requested = False
        self.stop_requested = False
        self.playback_error: Optional[Exception] = None
        self.task = asyncio.create_task(self.player_loop())

    async def player_loop(self) -> None:
        while not self.bot.is_closed():
            try:
                track = await asyncio.wait_for(self.queue.get(), timeout=300)
            except asyncio.TimeoutError:
                guild = self.bot.get_guild(self.guild_id)
                if guild and guild.voice_client:
                    await guild.voice_client.disconnect()
                self.current = None
                continue

            guild = self.bot.get_guild(self.guild_id)
            voice = guild.voice_client if guild else None
            if not voice or not voice.is_connected():
                self.current = None
                continue

            self.current = track
            self.next_track.clear()
            self.skip_requested = False
            self.stop_requested = False
            self.playback_error = None
            try:
                stream_url, stream_headers = await get_stream_data(track.page_url)
                source = discord.FFmpegPCMAudio(
                    stream_url,
                    executable=FFMPEG_EXECUTABLE,
                    before_options=ffmpeg_header_options(stream_headers),
                    options=FFMPEG_OPTIONS,
                )
                if voice.is_playing() or voice.is_paused():
                    voice.stop()
                    await asyncio.sleep(0.2)
                voice.play(
                    source,
                    after=lambda error: self.bot.loop.call_soon_threadsafe(
                        self._track_finished, error
                    ),
                )
                if self.text_channel:
                    try:
                        self.control_message = await self.text_channel.send(
                            embed=track_embed(track),
                            view=PlayerControls(self.bot, self.guild_id),
                        )
                    except discord.HTTPException as error:
                        print(f"Could not send now-playing message: {error}")
                await self.next_track.wait()
            except Exception as error:
                if self.text_channel:
                    await self.text_channel.send(f"⚠️ Не удалось включить **{track.title}**: `{error}`")
            finally:
                if self.control_message:
                    try:
                        await self.control_message.edit(view=None)
                    except discord.HTTPException:
                        pass
                    self.control_message = None
                if (
                    self.playback_error is None
                    and not self.skip_requested
                    and not self.stop_requested
                ):
                    if self.repeat_mode == "track":
                        await self.queue.put(track)
                    elif self.repeat_mode == "queue":
                        await self.queue.put(track)
                self.current = None

    def _track_finished(self, error: Optional[Exception]) -> None:
        self.playback_error = error
        if error:
            print(f"Playback error in guild {self.guild_id}: {error}")
        self.next_track.set()

    def skip(self) -> bool:
        guild = self.bot.get_guild(self.guild_id)
        voice = guild.voice_client if guild else None
        if not voice or not (voice.is_playing() or voice.is_paused()):
            return False
        self.skip_requested = True
        voice.stop()
        return True

    def shuffle(self) -> int:
        items = list(self.queue._queue)
        random.shuffle(items)
        self.queue._queue.clear()
        self.queue._queue.extend(items)
        return len(items)

    def remove(self, position: int) -> Optional[Track]:
        items = list(self.queue._queue)
        if position < 1 or position > len(items):
            return None
        removed = items.pop(position - 1)
        self.queue._queue.clear()
        self.queue._queue.extend(items)
        return removed

    def clear(self) -> int:
        self.stop_requested = True
        count = 0
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
                count += 1
            except asyncio.QueueEmpty:
                break
        return count


class PlayerControls(discord.ui.View):
    def __init__(self, bot: "MusicBot", guild_id: int):
        super().__init__(timeout=600)
        self.bot = bot
        self.guild_id = guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        member = interaction.user
        guild = self.bot.get_guild(self.guild_id)
        voice = guild.voice_client if guild else None
        if not isinstance(member, discord.Member) or not member.voice:
            await interaction.response.send_message(
                "Сначала зайдите в голосовой канал.", ephemeral=True
            )
            return False
        if voice and member.voice.channel != voice.channel:
            await interaction.response.send_message(
                "Зайдите в голосовой канал бота.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Пауза / продолжить", emoji="⏯️", style=discord.ButtonStyle.primary)
    async def toggle_pause(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        voice = interaction.guild.voice_client if interaction.guild else None
        if not voice:
            await interaction.response.send_message("Бот не подключён.", ephemeral=True)
        elif voice.is_paused():
            voice.resume()
            await interaction.response.send_message("▶️ Продолжаю.", ephemeral=True)
        elif voice.is_playing():
            voice.pause()
            await interaction.response.send_message("⏸️ Пауза.", ephemeral=True)
        else:
            await interaction.response.send_message("Сейчас ничего не играет.", ephemeral=True)

    @discord.ui.button(label="Пропустить", emoji="⏭️", style=discord.ButtonStyle.secondary)
    async def skip_track(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        player = self.bot.players.get(self.guild_id)
        if player and player.skip():
            await interaction.response.send_message("⏭️ Трек пропущен.", ephemeral=True)
        else:
            await interaction.response.send_message("Сейчас ничего не играет.", ephemeral=True)

    @discord.ui.button(label="Очередь", emoji="📋", style=discord.ButtonStyle.secondary)
    async def show_queue_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        player = self.bot.players.get(self.guild_id)
        queued = list(player.queue._queue)[:10] if player else []
        if not queued:
            text = "После текущего трека очередь пуста."
        else:
            text = "\n".join(
                f"{index}. **{track.title}**" for index, track in enumerate(queued, 1)
            )
        await interaction.response.send_message(text, ephemeral=True)

    @discord.ui.button(label="Повтор", emoji="🔁", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_repeat(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        player = self.bot.players.get(self.guild_id)
        if not player:
            await interaction.response.send_message("Проигрыватель не запущен.", ephemeral=True)
            return
        modes = {"off": "track", "track": "queue", "queue": "off"}
        labels = {"off": "выключен", "track": "текущий трек", "queue": "вся очередь"}
        player.repeat_mode = modes[player.repeat_mode]
        await interaction.response.send_message(
            f"🔁 Повтор: **{labels[player.repeat_mode]}**.", ephemeral=True
        )

    @discord.ui.button(label="Перемешать", emoji="🔀", style=discord.ButtonStyle.secondary, row=1)
    async def shuffle_queue(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        player = self.bot.players.get(self.guild_id)
        count = player.shuffle() if player else 0
        await interaction.response.send_message(
            f"🔀 Перемешано треков: **{count}**.", ephemeral=True
        )

    @discord.ui.button(label="Стоп", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def stop_player(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        guild = self.bot.get_guild(self.guild_id)
        voice = guild.voice_client if guild else None
        player = self.bot.players.get(self.guild_id)
        if player:
            player.clear()
        if voice:
            voice.stop()
            await voice.disconnect(force=True)
        if interaction.message:
            try:
                await interaction.message.edit(view=None)
            except discord.HTTPException:
                pass
        await interaction.followup.send("⏹️ Музыка остановлена.", ephemeral=True)


class SearchResultsView(discord.ui.View):
    def __init__(
        self, bot: "MusicBot", guild_id: int, user_id: int, entries: list[dict]
    ) -> None:
        super().__init__(timeout=90)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id

        options: list[discord.SelectOption] = []
        for entry in entries[:10]:
            url = str(entry.get("url") or entry.get("webpage_url") or "")
            if not url or len(url) > 100:
                continue
            title = str(entry.get("title") or "Без названия")
            uploader = str(entry.get("uploader") or "SoundCloud")
            duration = format_duration(entry.get("duration"))
            options.append(
                discord.SelectOption(
                    label=title[:100],
                    description=f"{uploader} • {duration}"[:100],
                    value=url,
                    emoji="🎵",
                )
            )

        select = discord.ui.Select(
            placeholder="Выберите трек — исполнитель и длительность указаны ниже",
            options=options,
        )
        select.callback = self.select_track
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "Это меню поиска другого пользователя.", ephemeral=True
            )
            return False
        return True

    async def select_track(self, interaction: discord.Interaction) -> None:
        select = self.children[0]
        if not isinstance(select, discord.ui.Select):
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        for child in self.children:
            child.disabled = True
        try:
            await interaction.message.edit(view=self)
        except discord.HTTPException:
            pass
        await enqueue_track(interaction, select.values[0])


class MusicBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.players: dict[int, GuildPlayer] = {}
        self.play_locks: dict[int, asyncio.Lock] = {}
        self.empty_channel_tasks: dict[int, asyncio.Task[None]] = {}

    def player_for(self, guild_id: int) -> GuildPlayer:
        if guild_id not in self.players:
            self.players[guild_id] = GuildPlayer(self, guild_id)
        return self.players[guild_id]

    def play_lock_for(self, guild_id: int) -> asyncio.Lock:
        if guild_id not in self.play_locks:
            self.play_locks[guild_id] = asyncio.Lock()
        return self.play_locks[guild_id]

    async def setup_hook(self) -> None:
        guild_id = os.getenv("DISCORD_GUILD_ID")
        if guild_id:
            guild = discord.Object(id=int(guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            print(f"Commands synced to test guild {guild_id}")
        else:
            await self.tree.sync()
            print("Global commands synced (they can take up to an hour to appear)")


bot = MusicBot()
autocomplete_cache: dict[str, tuple[float, list[app_commands.Choice[str]]]] = {}
autocomplete_tasks: dict[str, asyncio.Task[list[app_commands.Choice[str]]]] = {}


def guild_only(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None


def user_voice_channel(interaction: discord.Interaction) -> Optional[discord.VoiceChannel]:
    member = interaction.user
    if isinstance(member, discord.Member) and member.voice:
        channel = member.voice.channel
        if isinstance(channel, discord.VoiceChannel):
            return channel
    return None


@bot.event
async def on_ready() -> None:
    print(f"Logged in as {bot.user} (ID: {bot.user.id if bot.user else 'unknown'})")


async def disconnect_if_still_empty(guild_id: int) -> None:
    try:
        await asyncio.sleep(60)
        guild = bot.get_guild(guild_id)
        voice = guild.voice_client if guild else None
        if not voice or not voice.channel:
            return
        humans = [member for member in voice.channel.members if not member.bot]
        if humans:
            return

        player = bot.players.get(guild_id)
        if player:
            player.clear()
        voice.stop()
        await voice.disconnect(force=True)
        if player and player.text_channel:
            try:
                await player.text_channel.send(
                    "👋 В голосовом канале никого не было 1 минуту. "
                    "Музыка остановлена, очередь очищена."
                )
            except discord.HTTPException:
                pass
    except asyncio.CancelledError:
        pass
    finally:
        bot.empty_channel_tasks.pop(guild_id, None)


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    guild = member.guild
    voice = guild.voice_client
    if not voice or not voice.channel:
        task = bot.empty_channel_tasks.pop(guild.id, None)
        if task:
            task.cancel()
        return

    humans = [channel_member for channel_member in voice.channel.members if not channel_member.bot]
    existing_task = bot.empty_channel_tasks.get(guild.id)
    if humans:
        if existing_task:
            existing_task.cancel()
            bot.empty_channel_tasks.pop(guild.id, None)
    elif not existing_task or existing_task.done():
        bot.empty_channel_tasks[guild.id] = asyncio.create_task(
            disconnect_if_still_empty(guild.id)
        )


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
) -> None:
    original = getattr(error, "original", error)
    if isinstance(original, discord.NotFound) and original.code == 10062:
        print(f"Discord /{interaction.command.name if interaction.command else '?'} interaction expired")
        return
    print(f"Application command error: {error!r}")


async def enqueue_track(interaction: discord.Interaction, query: str) -> None:
    if not interaction.guild or interaction.guild_id is None:
        await interaction.followup.send("Команда работает только на сервере.", ephemeral=True)
        return
    channel = user_voice_channel(interaction)
    if not channel:
        await interaction.followup.send("Сначала зайдите в голосовой канал.", ephemeral=True)
        return

    async with bot.play_lock_for(interaction.guild_id):
        try:
            voice = interaction.guild.voice_client
            if voice is None:
                voice = await channel.connect(timeout=15.0, reconnect=False)
            elif voice.channel != channel:
                await voice.move_to(channel)

            track = await extract_track(query, interaction.user.mention)
            player = bot.player_for(interaction.guild_id)
            player.text_channel = interaction.channel
            await player.queue.put(track)
            await interaction.followup.send(
                f"✅ Выбрано: **{track.title}** — {track.uploader} "
                f"(`{format_duration(track.duration)}`)",
                ephemeral=True,
            )
        except asyncio.TimeoutError:
            stale_voice = interaction.guild.voice_client
            if stale_voice:
                await stale_voice.disconnect(force=True)
            await interaction.followup.send(
                "Не удалось подключиться к голосовому серверу Discord.", ephemeral=True
            )
        except Exception as error:
            await interaction.followup.send(
                f"Не удалось включить выбранный трек: `{error}`", ephemeral=True
            )


@bot.tree.command(name="play", description="Найти трек или включить его по ссылке")
@app_commands.describe(query="Название трека или ссылка")
async def play(interaction: discord.Interaction, query: str) -> None:
    interaction_age = (
        discord.utils.utcnow() - interaction.created_at
    ).total_seconds()
    print(f"Received /play interaction age={interaction_age:.3f}s")
    try:
        # Discord interactions must be acknowledged within about three seconds.
        # Do this before any validation because VPN latency can be significant.
        await interaction.response.defer(thinking=True)
    except discord.NotFound:
        print("Discord interaction expired before it could be acknowledged")
        return
    except discord.HTTPException as error:
        if error.code == 40060:
            print("Discord interaction was already acknowledged by another session")
            return
        raise

    if not guild_only(interaction):
        await interaction.followup.send("Команда работает только на сервере.", ephemeral=True)
        return
    if not query.startswith(("http://", "https://")):
        try:
            entries = await search_soundcloud(query, 10)
            if not entries:
                await interaction.followup.send("Ничего не найдено.", ephemeral=True)
                return
            await interaction.followup.send(
                "🔎 **Результаты SoundCloud**\n"
                "Выберите нужную версию по названию, исполнителю и длительности:",
                view=SearchResultsView(
                    bot, interaction.guild_id, interaction.user.id, entries
                ),
                ephemeral=True,
            )
        except Exception as error:
            await interaction.followup.send(
                f"Не удалось выполнить поиск: `{error}`", ephemeral=True
            )
        return
    channel = user_voice_channel(interaction)
    if not channel:
        await interaction.followup.send("Сначала зайдите в голосовой канал.", ephemeral=True)
        return

    async with bot.play_lock_for(interaction.guild_id):
        voice = interaction.guild.voice_client
        try:
            if voice is None:
                try:
                    voice = await channel.connect(timeout=15.0, reconnect=False)
                except asyncio.TimeoutError:
                    stale_voice = interaction.guild.voice_client
                    if stale_voice:
                        await stale_voice.disconnect(force=True)
                    await interaction.followup.send(
                        "Не удалось подключиться к голосовому серверу Discord за 15 секунд. "
                        "Проверьте VPN/сеть: Discord Voice требует UDP-соединение.",
                        ephemeral=True,
                    )
                    return
            elif voice.channel != channel:
                await voice.move_to(channel)

            track = await extract_track(query, interaction.user.mention)
            player = bot.player_for(interaction.guild_id)
            player.text_channel = interaction.channel
            await player.queue.put(track)
            position = player.queue.qsize()
            try:
                if player.current:
                    await interaction.followup.send(
                        f"➕ Добавлено в очередь (позиция {position}): **{track.title}**"
                    )
                else:
                    await interaction.followup.send(f"🔎 Найдено: **{track.title}**")
            except discord.HTTPException as error:
                print(f"Track queued, but confirmation message failed: {error}")
        except Exception as error:
            try:
                await interaction.followup.send(
                    f"Не удалось найти или добавить трек: `{error}`", ephemeral=True
                )
            except discord.HTTPException:
                print(f"Play command failed after interaction expired: {error}")


@play.autocomplete("query")
async def play_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    query = current.strip()
    if len(query) < 2:
        return []

    cached = autocomplete_cache.get(query.casefold())
    if cached and time.monotonic() - cached[0] < 120:
        return cached[1]

    async def load_choices() -> list[app_commands.Choice[str]]:
        try:
            entries = await search_soundcloud(query, 10)
            choices: list[app_commands.Choice[str]] = []
            for entry in entries:
                title = (entry.get("title") or "Без названия").strip()
                uploader = (
                    entry.get("uploader") or entry.get("channel") or "SoundCloud"
                ).strip()
                url = entry.get("url") or entry.get("webpage_url")
                if not url or len(str(url)) > 100:
                    continue
                duration = format_duration(entry.get("duration"))
                label = f"{title} — {uploader} • {duration}"[:100]
                choices.append(app_commands.Choice(name=label, value=str(url)))
            autocomplete_cache[query.casefold()] = (time.monotonic(), choices)
            return choices
        except Exception as error:
            print(f"Autocomplete search failed for {query!r}: {error}")
            return []
        finally:
            autocomplete_tasks.pop(query.casefold(), None)

    task = autocomplete_tasks.get(query.casefold())
    if task is None:
        task = asyncio.create_task(load_choices())
        autocomplete_tasks[query.casefold()] = task

    if task.done():
        return task.result()

    # Never wait here: autocomplete interactions have a very short lifetime and
    # the user's VPN adds enough latency to make even a 1.5 second wait unreliable.
    candidates = [
        value
        for key, value in autocomplete_cache.items()
        if query.casefold().startswith(key) and time.monotonic() - value[0] < 120
    ]
    if candidates:
        return candidates[-1][1]
    return [
        app_commands.Choice(
            name="Ищу в SoundCloud... через 3 секунды нажмите пробел",
            value=query,
        )
    ]


@bot.tree.command(name="skip", description="Пропустить текущий трек")
async def skip(interaction: discord.Interaction) -> None:
    player = bot.players.get(interaction.guild_id or 0)
    if not player or not player.skip():
        await interaction.response.send_message("Сейчас ничего не играет.", ephemeral=True)
        return
    await interaction.response.send_message("⏭️ Трек пропущен.")


@bot.tree.command(name="pause", description="Поставить музыку на паузу")
async def pause(interaction: discord.Interaction) -> None:
    voice = interaction.guild.voice_client if interaction.guild else None
    if not voice or not voice.is_playing():
        await interaction.response.send_message("Сейчас ничего не играет.", ephemeral=True)
        return
    voice.pause()
    await interaction.response.send_message("⏸️ Пауза.")


@bot.tree.command(name="resume", description="Продолжить воспроизведение")
async def resume(interaction: discord.Interaction) -> None:
    voice = interaction.guild.voice_client if interaction.guild else None
    if not voice or not voice.is_paused():
        await interaction.response.send_message("Музыка не стоит на паузе.", ephemeral=True)
        return
    voice.resume()
    await interaction.response.send_message("▶️ Продолжаю.")


@bot.tree.command(name="queue", description="Показать очередь треков")
async def show_queue(interaction: discord.Interaction) -> None:
    player = bot.players.get(interaction.guild_id or 0)
    if not player or (not player.current and player.queue.empty()):
        await interaction.response.send_message("Очередь пуста.", ephemeral=True)
        return
    lines = []
    if player.current:
        lines.append(f"Сейчас: **{player.current.title}**")
    queued = list(player.queue._queue)[:10]
    lines.extend(f"{index}. **{track.title}**" for index, track in enumerate(queued, 1))
    if player.queue.qsize() > 10:
        lines.append(f"…и ещё {player.queue.qsize() - 10}")
    await interaction.response.send_message("\n".join(lines))


@bot.tree.command(name="nowplaying", description="Показать текущий трек")
async def now_playing(interaction: discord.Interaction) -> None:
    player = bot.players.get(interaction.guild_id or 0)
    if not player or not player.current:
        await interaction.response.send_message("Сейчас ничего не играет.", ephemeral=True)
        return
    labels = {"off": "выключен", "track": "трек", "queue": "очередь"}
    embed = track_embed(player.current)
    embed.add_field(
        name="Режим повтора", value=labels[player.repeat_mode], inline=True
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="loop", description="Настроить повтор музыки")
@app_commands.choices(
    mode=[
        app_commands.Choice(name="Выключить", value="off"),
        app_commands.Choice(name="Повторять трек", value="track"),
        app_commands.Choice(name="Повторять очередь", value="queue"),
    ]
)
async def loop_mode(
    interaction: discord.Interaction, mode: app_commands.Choice[str]
) -> None:
    player = bot.player_for(interaction.guild_id or 0)
    player.repeat_mode = mode.value
    await interaction.response.send_message(
        f"🔁 Режим повтора: **{mode.name}**.", ephemeral=True
    )


@bot.tree.command(name="shuffle", description="Перемешать очередь")
async def shuffle_command(interaction: discord.Interaction) -> None:
    player = bot.players.get(interaction.guild_id or 0)
    count = player.shuffle() if player else 0
    await interaction.response.send_message(
        f"🔀 Перемешано треков: **{count}**.", ephemeral=True
    )


@bot.tree.command(name="remove", description="Удалить трек из очереди по номеру")
@app_commands.describe(position="Номер трека из команды /queue")
async def remove_track(interaction: discord.Interaction, position: int) -> None:
    player = bot.players.get(interaction.guild_id or 0)
    removed = player.remove(position) if player else None
    if not removed:
        await interaction.response.send_message(
            "В очереди нет трека с таким номером.", ephemeral=True
        )
        return
    await interaction.response.send_message(
        f"🗑️ Удалено из очереди: **{removed.title}**.", ephemeral=True
    )


@bot.tree.command(name="stop", description="Остановить музыку, очистить очередь и выйти")
async def stop(interaction: discord.Interaction) -> None:
    try:
        await interaction.response.defer(thinking=True)
    except discord.NotFound:
        print("Discord /stop interaction expired before it could be acknowledged")
        return

    voice = interaction.guild.voice_client if interaction.guild else None
    player = bot.players.get(interaction.guild_id or 0)
    if player:
        player.clear()
    if voice:
        voice.stop()
        await voice.disconnect()
    await interaction.followup.send("⏹️ Музыка остановлена, очередь очищена.")


def acquire_single_instance() -> socket.socket:
    lock_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock_socket.bind(("127.0.0.1", 38472))
        lock_socket.listen(1)
    except OSError as error:
        lock_socket.close()
        raise RuntimeError(
            "MusicBot уже запущен. Остановите старый процесс перед новым запуском."
        ) from error
    return lock_socket


if __name__ == "__main__":
    instance_lock = acquire_single_instance()
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError(
            "DISCORD_TOKEN is missing. Copy .env.example to .env and add the bot token."
        )
    bot.run(token)
