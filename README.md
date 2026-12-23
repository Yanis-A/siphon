<img src=".github/logo.svg" width="72" height="72" alt="">

# Siphon

A private, local alternative to NoTube-style converters. Paste a link from YouTube, SoundCloud, Vimeo, Bandcamp and [hundreds of other sites](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md), pick a format, get the file. No ads, no upload, no file size limit: everything runs on your machine.

- **Audio:** MP3 (320 / 256 / 192 / 128 kbps), WAV, FLAC, M4A, with title, artist and a square cover embedded (MP3, FLAC, M4A)
- **Video:** MP4 from 360p up to 4K, H.264 + AAC whenever the site offers it (plays everywhere and in any editor)
- **Playlists:** whole playlists into their own numbered folder
- **Search:** no link at hand? Type a song and an artist (*Justice Hurricane*) and pick from YouTube Music's songs shelf, with cover, album and length. No account needed.
- **Spotify:** paste a track, an album or a public playlist. Spotify's own audio is DRM-protected and left alone: Siphon reads the track list and fetches each song from YouTube Music's songs shelf, the label-delivered studio version, keeping only a match with the same title, artist and length to within two seconds. The music video, a live take or a demo is never taken for the song. Tracks with no sure match are skipped and named; running a playlist again only fetches what was added. Without an account Spotify shows the first 100 tracks of a playlist, and none of a private one.
- **Destinations:** named folders that carry their own format: a *Samples* folder in WAV, a *Music* folder in MP3 320. One click sets where the file goes and what it is.
- **Tracks:** split a mix or a DJ set into one file per track. Siphon uses the site's chapter markers when there are any, and otherwise reads the tracklist out of the description: `12:34 Artist – Title` and the dozen shapes that line comes in. The cut loses no quality and every piece keeps the cover and tags. In WAV and FLAC it lands on the exact sample, which is what you want for sampling; MP3 and M4A are stream-copied, so their cuts snap to the format's ~20 ms frames.
- Parallel downloads, live progress, cancel and retry
- English and French interface

## Run it

Download the archive for your system from the [latest release](https://github.com/Yanis-A/siphon/releases/latest), unpack it anywhere, and launch Siphon from the folder. It carries its own Python, so there is nothing to install first. The first launch fetches the download engine (yt-dlp, Deno, FFmpeg: about 80 MB, once). After that, Siphon opens in a second, in a window of its own.

| System | Archive |
|---|---|
| Windows | [`Siphon-windows-x64.zip`](https://github.com/Yanis-A/siphon/releases/latest/download/Siphon-windows-x64.zip) |
| macOS, Apple Silicon (M1 and later) | [`Siphon-macos-arm64.tar.gz`](https://github.com/Yanis-A/siphon/releases/latest/download/Siphon-macos-arm64.tar.gz) |
| macOS, Intel | [`Siphon-macos-x64.tar.gz`](https://github.com/Yanis-A/siphon/releases/latest/download/Siphon-macos-x64.tar.gz) |
| Linux | [`Siphon-linux-x64.tar.gz`](https://github.com/Yanis-A/siphon/releases/latest/download/Siphon-linux-x64.tar.gz) |

Siphon is not signed with a paid certificate, so Windows and macOS each warn once that it comes from an unknown developer. That is all the warning means.

**Windows:** right-click the zip, *Extract All*, then double-click `Siphon.bat` in the extracted folder (from inside the zip it cannot run). If Windows says it protected your PC, click *More info*, then *Run anyway*.

**macOS:** double-click the archive to unpack it, then double-click `Siphon.command`. The first time, macOS refuses to open it: go to *System Settings → Privacy & Security*, scroll to the line about `Siphon.command`, click *Open Anyway* and confirm. On macOS 14 and older, right-click `Siphon.command` → *Open* does the same. Every launch after that is a plain double-click.

**Linux:** `tar -xzf Siphon-linux-x64.tar.gz`, then `./Siphon/Siphon.command`.

**From the source:** clone the repository and run the same launcher. Without a bundled Python it uses yours, 3.10 or newer: on Windows, tick *Add python.exe to PATH* when installing it; on Debian and Ubuntu, `sudo apt install python3-venv python3-tk` (the second one only for the folder picker).

Files go to `Downloads/Siphon` by default. Add more destinations from the settings (slider icon): each one is a folder plus the format it exists for, and they show up as a row of buttons under the download button.

The window is drawn by Chrome, Brave or Edge, the first one installed (every Windows has Edge, kept last because it signs a fresh profile in to your Microsoft account by itself; Siphon turns that off). It runs in a profile of its own under `data/window`, so it never mixes with your browsing, and it reopens where and at the size you left it. On Windows it stays narrow, since the page needs no more: maximizing gives it the full height at its own width, and maximizing again puts it back. On a machine with none of them, or if you pick *A browser tab* in settings, Siphon opens in your usual browser instead.

While a download runs out of sight, below the fold, a bar at the bottom of the window shows how it is going; click it to jump to the list. If Siphon is not in front when a download ends, it says so with a desktop notification (the browser asks once, at your first download).

On Windows, a finished download can be dragged from the list straight into a DAW or a folder. What the DAW gets is the file in your download folder, not a copy.

Siphon quits on its own about a minute and a half after you close its window, 10 minutes after you close its browser tab (never while something is downloading), or right away with the power button.

## Engine

Siphon drives [yt-dlp](https://github.com/yt-dlp/yt-dlp), with [Deno](https://deno.com) to solve YouTube's JavaScript challenges and a bundled [FFmpeg](https://ffmpeg.org) for conversion. Nothing to install by hand.

YouTube changes often, so yt-dlp is updated automatically about once a day (Deno once a week) when you open Siphon. If a site suddenly starts failing, open settings and press **Update engine**.

## When a download fails

| Message | What to do |
| --- | --- |
| *The site blocked the download* | Update the engine, then retry. |
| *YouTube wants to check you're not a bot* | Wait a few minutes, or switch networks (VPNs often trigger it). |
| *Age-restricted / members only / private* | Needs a signed-in account; Siphon doesn't use your cookies. |

The raw error from yt-dlp is shown under each failed download, and the full log is in `data/siphon.log`.

## Files

```
Siphon.bat / Siphon.command   launchers
Siphon.ico                    icon, for a desktop or Start Menu shortcut
runtime/                      Python, in the downloaded archives only
siphon/app.py                 local server (127.0.0.1 only) and download queue
siphon/setup_env.py           first-run engine install / repair
siphon/web/index.html         interface, including the waveform editor
data/                         settings, logs, cache, temp files, the window's profile (created at runtime)
.venv/                        private Python environment (created at runtime)
tools/build_release.py        builds the archives (repository only)
```

Delete the folder to uninstall.

Download only what you have the right to use.

## Releasing

`python tools/build_release.py` builds the four archives into `dist/`, each with a standalone CPython from [python-build-standalone](https://github.com/astral-sh/python-build-standalone), checked against its published checksums. Pushing a tag that matches `VERSION` in `siphon/app.py` (`v1.2.0`) makes the *Release* workflow build them, launch each one on Windows, macOS and Linux until it answers with its engine installed, and prepare a draft release with them.

## License

Siphon is MIT licensed: do what you like with it, keep the notice, and it comes with no warranty. See [LICENSE](LICENSE).

That covers Siphon's own code. The engine it drives keeps its own terms, listed below.

## Credits

[yt-dlp](https://github.com/yt-dlp/yt-dlp) (Unlicense), [Deno](https://deno.com) (MIT), FFmpeg via [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg), [Lucide](https://lucide.dev) icons (ISC), [Archivo](https://github.com/Omnibus-Type/Archivo) typeface (SIL OFL 1.1).
