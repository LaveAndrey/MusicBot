# Discord Music Bot

A Python music bot for listening with friends in Discord voice channels. Search SoundCloud, choose a result, and manage a separate playback queue for each server.

Built by **Worki4**. Used with friends; currently not hosted.

## Features

- SoundCloud search with a selection menu and cached autocomplete suggestions.
- Direct media URL extraction through yt-dlp (availability depends on the source).
- Per-server queues, shuffle, removal, pause, resume, and skip.
- Now-playing cards with title, uploader, duration, and artwork when available.
- Interactive playback buttons, restricted to users in the bot's voice channel.
- Automatic disconnect after one minute with no human listeners, or five minutes waiting for a queued track.

The bot interface is currently in Russian; this documentation is in English.

## Stack and design

**Python 3.10+ · discord.py · asyncio · yt-dlp · FFmpeg · python-dotenv**

Each server has a `GuildPlayer` with an `asyncio.Queue` and a background playback task. Blocking search and extraction run through `asyncio.to_thread` so they do not block the event loop. Per-server locks serialize connection and enqueue operations. FFmpeg streams audio to Discord; its completion callback signals the event loop through `call_soon_threadsafe`.

## Commands

| Command | Purpose |
| --- | --- |
| `/play query` | Search SoundCloud or enqueue a direct media URL |
| `/queue` | Show the current track and upcoming tracks |
| `/nowplaying` | Show the current track card |
| `/pause`, `/resume` | Control playback |
| `/skip` | Skip the current track |
| `/shuffle` | Shuffle upcoming tracks |
| `/remove position` | Remove a queued track by its position |
| `/loop mode` | Set repetition mode; see known limitations below |
| `/stop` | Stop playback, clear the queue, and disconnect |

## Run locally

Install Python 3.10+ and FFmpeg. Make sure `ffmpeg` is available on your PATH.

```sh
python -m venv .venv
```

Activate the virtual environment:

```sh
# Linux / macOS
source .venv/bin/activate
```

```powershell
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
```

Install dependencies:

```sh
python -m pip install -r requirements.txt
```

Copy `.env.example` to `.env`. Fill in `DISCORD_TOKEN` with your own bot token. Optionally set `DISCORD_GUILD_ID` to your development server ID; leave it blank for global command syncing.

Add your bot to a Discord server with the `bot` and `applications.commands` scopes. It needs View Channels, Send Messages, Embed Links, Connect, and Speak permissions in the relevant channels.

```sh
python bot.py
```

Join a voice channel and use `/play`. Voice connectivity requires working network access to Discord, including UDP. Media availability depends on the source and yt-dlp support. DRM-protected media may be unavailable.

## Current limitations

- Queues and settings are in memory and disappear on restart.
- `track` and `queue` repeat modes currently both append the finished track to the end of the queue. Single-track repeat needs correction.
- Playback buttons check voice-channel membership, but slash playback controls do not consistently enforce the same restriction. Use on trusted servers until this is improved.
- Direct URLs are passed to yt-dlp without a source allowlist. Do not expose this version to untrusted users or run it on a sensitive network.
- Some error messages include underlying exception details.
- Dependency versions have ranges rather than a lockfile.
- This publication copy was checked statically; live Discord playback has not been tested during this review.

## Configuration safety

Never commit `.env`, bot tokens, logs, virtual environments, or repository history from an unreviewed archive. The included `.env.example` is blank. If a token has been shared, reset it before running the bot again.

## Next improvements

- Correct single-track repeat and playback failure recovery.
- Apply consistent authorization checks to slash commands.
- Restrict direct URL sources and sanitize user-facing errors.
- Add focused tests for queue behavior and player lifecycle.

## Contact

[Worki4 on GitHub](https://github.com/LaveAndrey) · [Telegram](https://t.me/andrey_worki4)
