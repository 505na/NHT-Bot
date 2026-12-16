import asyncio
import concurrent.futures
import io
import logging
import math
import os
import shutil
import struct
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import discord
import yt_dlp

try:
    import imageio_ffmpeg
except ImportError:
    imageio_ffmpeg = None

HELP_COMMANDS = (
    "`!join` — dołącza do Twojego kanału głosowego.",
    "`!play <link YouTube>` — dodaje utwór do kolejki.",
    "`!testtone` — odtwarza lokalny testowy sygnał 440 Hz.",
    "`!pause` / `!resume` — wstrzymuje lub wznawia odtwarzanie.",
    "`!musicstop` — zatrzymuje odtwarzanie.",
    "`!leave` — rozłącza bota z kanałem głosowym.",
)
PROGRESS_REFRESH_SECONDS = 15
QUEUE_DISPLAY_LIMIT = 20


def resolve_ffmpeg_executable() -> str | None:
    configured_executable = os.getenv("FFMPEG_BINARY")
    if configured_executable:
        configured_executable = shutil.which(configured_executable) or configured_executable
        if os.path.isfile(configured_executable):
            return configured_executable

    system_executable = shutil.which("ffmpeg")
    if system_executable:
        return system_executable

    if imageio_ffmpeg is not None:
        try:
            bundled_executable = imageio_ffmpeg.get_ffmpeg_exe()
            if os.path.isfile(bundled_executable):
                return bundled_executable
        except (OSError, RuntimeError):
            logging.exception("Nie udało się znaleźć wbudowanego FFmpeg.")

    return None


def create_test_tone_stream(duration_seconds: int = 10) -> io.BytesIO:
    sample_rate = 48000
    frame_count = sample_rate * duration_seconds
    pcm = bytearray(frame_count * 4)

    for frame in range(frame_count):
        sample = round(8000 * math.sin(2 * math.pi * 440 * frame / sample_rate))
        struct.pack_into("<hh", pcm, frame * 4, sample, sample)

    return io.BytesIO(pcm)


@dataclass
class Track:
    url: str
    title: str
    artist: str
    thumbnail: str | None
    duration: int
    requester_id: int


@dataclass
class MusicPlayer:
    guild: discord.Guild
    voice_client: discord.VoiceClient
    owner_user_id: int
    queue: deque[Track] = field(default_factory=deque)
    current: Track | None = None
    panel: discord.Message | None = None
    position: float = 0
    started_at: float | None = None
    generation: int = 0
    progress_task: asyncio.Task[None] | None = None
    status: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


players: dict[int, MusicPlayer] = {}


async def cleanup() -> None:
    for player in tuple(players.values()):
        player.generation += 1
        await cancel_progress_task(player)
    players.clear()


def extract_youtube_track(url: str, requester_id: int) -> Track:
    options = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }
    with yt_dlp.YoutubeDL(options) as youtube_dl:
        info = youtube_dl.extract_info(url, download=False)

    if not isinstance(info, dict):
        raise yt_dlp.utils.DownloadError("Nie znaleziono filmu YouTube.")

    title = str(info.get("title") or "Nieznany tytuł")
    return Track(
        url=str(info.get("webpage_url") or url),
        title=title,
        artist=str(
            info.get("artist")
            or info.get("creator")
            or info.get("channel")
            or info.get("uploader")
            or "Nieznany wykonawca"
        ),
        thumbnail=str(info["thumbnail"]) if info.get("thumbnail") else None,
        duration=int(info.get("duration") or 0),
        requester_id=requester_id,
    )


def extract_youtube_audio(url: str) -> str:
    options = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }
    with yt_dlp.YoutubeDL(options) as youtube_dl:
        info = youtube_dl.extract_info(url, download=False)

    if not isinstance(info, dict) or not info.get("url"):
        raise yt_dlp.utils.DownloadError("Nie znaleziono strumienia audio.")
    return str(info["url"])


def is_youtube_url(url: str) -> bool:
    try:
        parsed_url = urlsplit(url)
    except ValueError:
        return False

    return (
        parsed_url.scheme == "https"
        and parsed_url.hostname is not None
        and parsed_url.hostname.casefold()
        in {
            "youtube.com",
            "www.youtube.com",
            "music.youtube.com",
            "m.youtube.com",
            "youtu.be",
            "www.youtu.be",
        }
    )


def format_duration(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    minutes, seconds_remainder = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds_remainder:02d}"
    return f"{minutes}:{seconds_remainder:02d}"


def get_position(player: MusicPlayer) -> float:
    position = player.position
    if player.started_at is not None and player.voice_client.is_playing():
        position += time.monotonic() - player.started_at
    if player.current is not None and player.current.duration:
        position = min(position, player.current.duration)
    return position


def build_panel_embed(player: MusicPlayer) -> discord.Embed:
    track = player.current
    embed = discord.Embed(
        title="🎵 Panel muzyczny",
        color=discord.Color.blurple(),
    )
    if track is None:
        embed.description = player.status or "Nic nie jest teraz odtwarzane."
    else:
        embed.description = (
            f"**[{track.title}]({track.url})**\n"
            f"🎤 **Wykonawca:** {track.artist}"
        )
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)

        position = get_position(player)
        if track.duration:
            progress_length = 20
            completed = min(
                progress_length - 1,
                int(progress_length * position / track.duration),
            )
            progress_bar = "▬" * completed + "🔘" + "▬" * (
                progress_length - completed - 1
            )
            duration_text = (
                f"{format_duration(position)} {progress_bar} "
                f"{format_duration(track.duration)}"
            )
        else:
            duration_text = "Nieznany"
        embed.add_field(name="Czas", value=duration_text, inline=False)
        embed.add_field(
            name="Dodany przez",
            value=f"<@{track.requester_id}>",
            inline=True,
        )

    embed.add_field(name="Utwory w kolejce", value=str(len(player.queue)), inline=True)
    if player.status and track is not None:
        embed.add_field(name="Status", value=player.status, inline=False)
    embed.set_footer(text="Sterowanie muzyką • dostępne tylko dla właściciela bota")
    return embed


def build_queue_embed(player: MusicPlayer) -> discord.Embed:
    embed = discord.Embed(
        title="🎶 Kolejka odtwarzania",
        color=discord.Color.blurple(),
    )
    entries = []
    if player.current is not None:
        entries.append(
            f"▶️ **Teraz:** [{player.current.title}]({player.current.url})"
        )
    entries.extend(
        f"`{index}.` [{track.title}]({track.url}) — <@{track.requester_id}>"
        for index, track in enumerate(player.queue, start=1)
    )
    if not entries:
        embed.description = "Kolejka jest pusta."
    else:
        embed.description = "\n".join(entries[:QUEUE_DISPLAY_LIMIT])
        if len(entries) > QUEUE_DISPLAY_LIMIT:
            embed.set_footer(
                text=f"Pokazano {QUEUE_DISPLAY_LIMIT} z {len(entries)} utworów."
            )
    return embed


async def connect_to_voice_channel(
    guild: discord.Guild,
    channel: discord.VoiceChannel | discord.StageChannel,
) -> discord.VoiceClient:
    voice_client = guild.voice_client
    if voice_client is not None and voice_client.is_connected():
        if voice_client.channel != channel:
            await voice_client.move_to(channel)
        return voice_client

    if voice_client is not None:
        try:
            await voice_client.disconnect(force=True)
        except (discord.DiscordException, OSError):
            logging.warning(
                "Nie udało się rozłączyć starego, nieaktywnego klienta głosowego.",
                exc_info=True,
            )

    return await channel.connect(timeout=30.0, reconnect=True)


async def update_panel(player: MusicPlayer, *, remove_controls: bool = False) -> None:
    if player.panel is None:
        return
    view = None if remove_controls else MusicControlView(player)
    try:
        await player.panel.edit(embed=build_panel_embed(player), view=view)
    except discord.NotFound:
        logging.info("Panel muzyczny na serwerze %s został usunięty.", player.guild.id)
        player.panel = None
    except discord.HTTPException:
        logging.exception(
            "Nie udało się zaktualizować panelu muzycznego na serwerze %s.",
            player.guild.id,
        )


async def ensure_panel(
    player: MusicPlayer,
    channel: discord.abc.Messageable,
) -> None:
    if player.panel is None:
        player.panel = await channel.send(
            embed=build_panel_embed(player),
            view=MusicControlView(player),
        )
    else:
        await update_panel(player)


async def cancel_progress_task(player: MusicPlayer) -> None:
    task = player.progress_task
    player.progress_task = None
    if task is not None and task is not asyncio.current_task():
        task.cancel()


async def refresh_progress(player: MusicPlayer, generation: int) -> None:
    try:
        while player.current is not None and player.generation == generation:
            await asyncio.sleep(PROGRESS_REFRESH_SECONDS)
            if player.current is not None and player.generation == generation:
                await update_panel(player)
    except asyncio.CancelledError:
        raise


async def start_next_track(player: MusicPlayer) -> None:
    async with player.lock:
        if player.current is not None:
            return
        await _start_next_track_locked(player)


async def _start_next_track_locked(player: MusicPlayer) -> None:
    await cancel_progress_task(player)
    player.current = None
    player.position = 0
    player.started_at = None
    player.status = None

    while player.queue:
        track = player.queue.popleft()
        try:
            stream_url = await asyncio.to_thread(extract_youtube_audio, track.url)
        except yt_dlp.utils.DownloadError:
            logging.exception("Nie udało się pobrać strumienia utworu: %s", track.url)
            player.status = f"Nie udało się odczytać „{track.title}”; pomijam utwór."
            continue

        if not player.voice_client.is_connected():
            player.queue.appendleft(track)
            player.status = "Bot został rozłączony z kanału głosowego."
            break

        try:
            ffmpeg_executable = resolve_ffmpeg_executable()
            if ffmpeg_executable is None:
                raise OSError("Nie znaleziono programu FFmpeg.")
            source = discord.FFmpegPCMAudio(
                stream_url,
                executable=ffmpeg_executable,
                before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
                options="-vn",
            )
            player.current = track
            player.position = 0
            player.started_at = time.monotonic()
            player.generation += 1
            generation = player.generation
            loop = asyncio.get_running_loop()
            player.voice_client.play(
                source,
                after=lambda error: schedule_track_finished(
                    loop,
                    player,
                    generation,
                    error,
                ),
            )
        except (OSError, discord.DiscordException):
            logging.exception("Nie udało się rozpocząć odtwarzania audio.")
            player.queue.appendleft(track)
            player.current = None
            player.position = 0
            player.started_at = None
            player.status = "Nie udało się odtworzyć audio. Sprawdź instalację FFmpeg."
            break

        player.progress_task = asyncio.create_task(
            refresh_progress(player, generation)
        )
        await update_panel(player)
        return

    if player.status is None:
        player.status = "Odtwarzanie zakończone. Kolejka jest pusta."
    await update_panel(player)


def schedule_track_finished(
    loop: asyncio.AbstractEventLoop,
    player: MusicPlayer,
    generation: int,
    error: Exception | None,
) -> None:
    if error is not None:
        logging.error("Błąd odtwarzania audio: %s", error)
    future = asyncio.run_coroutine_threadsafe(
        finish_track(player, generation),
        loop,
    )

    def report_error(result: concurrent.futures.Future[None]) -> None:
        try:
            result.result()
        except concurrent.futures.CancelledError:
            return
        except Exception as error:
            logging.error(
                "Nie udało się przejść do następnego utworu.",
                exc_info=(type(error), error, error.__traceback__),
            )

    future.add_done_callback(report_error)


async def finish_track(player: MusicPlayer, generation: int) -> None:
    async with player.lock:
        if player.generation != generation:
            return
        player.current = None
        await _start_next_track_locked(player)


async def skip_track(player: MusicPlayer) -> None:
    async with player.lock:
        player.generation += 1
        if player.voice_client.is_playing() or player.voice_client.is_paused():
            player.voice_client.stop()
        player.current = None
        await _start_next_track_locked(player)


async def stop_playback(player: MusicPlayer) -> None:
    async with player.lock:
        player.generation += 1
        player.queue.clear()
        player.current = None
        player.position = 0
        player.started_at = None
        player.status = "Odtwarzanie zatrzymane."
        await cancel_progress_task(player)
        if player.voice_client.is_playing() or player.voice_client.is_paused():
            player.voice_client.stop()
        await update_panel(player)


async def authorize_interaction(
    interaction: discord.Interaction,
    player: MusicPlayer,
) -> bool:
    if interaction.user.id == player.owner_user_id:
        return True
    await interaction.response.send_message(
        "Tylko właściciel bota może sterować muzyką.",
        ephemeral=True,
    )
    return False


class MusicControlView(discord.ui.View):
    def __init__(self, player: MusicPlayer) -> None:
        super().__init__(timeout=None)
        self.player = player
        self.toggle_button.label = (
            "Wznów" if player.voice_client.is_paused() else "Pauza"
        )
        self.toggle_button.disabled = player.current is None
        self.skip_button.disabled = player.current is None or not player.queue
        self.stop_button.disabled = player.current is None and not player.queue

    @discord.ui.button(
        label="Pauza",
        emoji="⏯️",
        style=discord.ButtonStyle.primary,
    )
    async def toggle_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button["MusicControlView"],
    ) -> None:
        if not await authorize_interaction(interaction, self.player):
            return
        player = self.player
        if player.current is None:
            await interaction.response.send_message(
                "Nie ma teraz odtwarzanej muzyki.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        if player.voice_client.is_paused():
            player.started_at = time.monotonic()
            player.voice_client.resume()
        elif player.voice_client.is_playing():
            player.position = get_position(player)
            player.started_at = None
            player.voice_client.pause()
        await update_panel(player)

    @discord.ui.button(
        label="Następny utwór",
        emoji="⏭️",
        style=discord.ButtonStyle.secondary,
    )
    async def skip_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button["MusicControlView"],
    ) -> None:
        if not await authorize_interaction(interaction, self.player):
            return
        await interaction.response.defer()
        await skip_track(self.player)

    @discord.ui.button(
        label="Zatrzymaj",
        emoji="⏹️",
        style=discord.ButtonStyle.danger,
    )
    async def stop_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button["MusicControlView"],
    ) -> None:
        if not await authorize_interaction(interaction, self.player):
            return
        await interaction.response.defer()
        await stop_playback(self.player)

    @discord.ui.button(
        label="Pokaż kolejkę",
        emoji="📃",
        style=discord.ButtonStyle.secondary,
    )
    async def queue_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button["MusicControlView"],
    ) -> None:
        if not await authorize_interaction(interaction, self.player):
            return
        await interaction.response.send_message(
            embed=build_queue_embed(self.player),
            ephemeral=True,
        )


async def handle_music_command(
    message: discord.Message,
    owner_user_id: int,
) -> bool:
    parts = message.content.strip().split(maxsplit=1)
    command = parts[0].casefold()
    if command not in {
        "!join",
        "!play",
        "!testtone",
        "!pause",
        "!resume",
        "!musicstop",
        "!leave",
    }:
        return False

    if message.author.id != owner_user_id:
        await message.channel.send(
            f"{message.author.mention}, nie masz uprawnień do używania tej komendy."
        )
        return True

    if message.guild is None or not isinstance(message.author, discord.Member):
        await message.channel.send("Tej komendy można używać tylko na serwerze.")
        return True

    guild = message.guild
    voice_client = guild.voice_client

    if command in {"!join", "!play", "!testtone"}:
        voice_state = message.author.voice
        if voice_state is None or not isinstance(
            voice_state.channel, (discord.VoiceChannel, discord.StageChannel)
        ):
            await message.channel.send("Najpierw dołącz do kanału głosowego.")
            return True

        bot_permissions = guild.me.guild_permissions
        if not bot_permissions.connect:
            await message.channel.send(
                "Bot nie ma uprawnienia `Połącz` na tym serwerze."
            )
            return True

        track = None
        if command == "!play":
            if len(parts) != 2 or not is_youtube_url(parts[1]):
                await message.channel.send(
                    "Użycie: `!play <link do filmu YouTube>`"
                )
                return True

            try:
                track = await asyncio.to_thread(
                    extract_youtube_track,
                    parts[1],
                    message.author.id,
                )
            except yt_dlp.utils.DownloadError:
                logging.exception("Nie udało się odczytać filmu YouTube.")
                await message.channel.send(
                    "Nie udało się odczytać filmu. Sprawdź link i spróbuj ponownie."
                )
                return True

        try:
            voice_client = await connect_to_voice_channel(
                guild,
                voice_state.channel,
            )
        except (
            discord.Forbidden,
            discord.HTTPException,
            discord.ClientException,
            asyncio.TimeoutError,
            OSError,
        ):
            logging.exception(
                "Nie udało się połączyć z kanałem głosowym na serwerze %s.",
                guild.id,
            )
            await message.channel.send(
                "Nie udało się połączyć z kanałem głosowym. Sprawdź uprawnienia bota."
            )
            return True

        if command == "!join":
            player = players.get(guild.id)
            if player is not None:
                player.voice_client = voice_client
            await message.channel.send(
                f"Dołączono do kanału głosowego **{voice_state.channel.name}**."
            )
            return True

        if command == "!testtone":
            player = players.get(guild.id)
            if player is not None:
                if player.current is not None or voice_client.is_playing():
                    await stop_playback(player)
                player.voice_client = voice_client
            try:
                voice_client.play(discord.PCMAudio(create_test_tone_stream()))
            except (discord.DiscordException, OSError):
                logging.exception("Nie udało się odtworzyć testowego tonu.")
                await message.channel.send(
                    "Nie udało się uruchomić testowego tonu głosowego."
                )
                return True
            await message.channel.send(
                "Odtwarzam 10-sekundowy lokalny testowy sygnał 440 Hz."
            )
            return True

        assert track is not None
        player = players.get(guild.id)
        if player is None:
            player = MusicPlayer(guild, voice_client, owner_user_id)
            players[guild.id] = player
        else:
            player.voice_client = voice_client
        player.queue.append(track)
        try:
            if player.current is None:
                await start_next_track(player)
            await ensure_panel(player, message.channel)
        except discord.HTTPException:
            logging.exception("Nie udało się wyświetlić panelu muzycznego.")
            await message.channel.send(
                "Nie udało się wyświetlić panelu muzycznego. Sprawdź uprawnienia bota."
            )
        return True

    if voice_client is None or not voice_client.is_connected():
        await message.channel.send("Bot nie jest połączony z kanałem głosowym.")
        return True

    player = players.get(guild.id)
    if command in {"!pause", "!resume"}:
        if player is None or player.current is None:
            await message.channel.send("Nie ma teraz odtwarzanej muzyki.")
            return True
        if command == "!pause":
            if not voice_client.is_playing():
                await message.channel.send("Nie ma teraz odtwarzanej muzyki.")
                return True
            player.position = get_position(player)
            player.started_at = None
            voice_client.pause()
        else:
            if not voice_client.is_paused():
                await message.channel.send("Odtwarzanie nie jest wstrzymane.")
                return True
            player.started_at = time.monotonic()
            voice_client.resume()
        await update_panel(player)
    elif command == "!musicstop":
        if player is None or (player.current is None and not player.queue):
            await message.channel.send("Nie ma teraz odtwarzanej muzyki.")
            return True
        await stop_playback(player)
    else:
        if player is not None:
            await stop_playback(player)
            player.status = "Bot rozłączono z kanałem głosowym."
            await update_panel(player, remove_controls=True)
        try:
            await voice_client.disconnect()
        except (discord.Forbidden, discord.HTTPException, discord.ClientException):
            logging.exception(
                "Nie udało się rozłączyć z kanałem głosowym na serwerze %s.",
                guild.id,
            )
            if player is not None:
                await update_panel(player)
            await message.channel.send(
                "Nie udało się rozłączyć bota z kanału głosowego."
            )
            return True
        if player is not None:
            players.pop(guild.id, None)
        await message.channel.send("Rozłączono z kanałem głosowym.")
    return True
