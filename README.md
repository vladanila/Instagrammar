# Instagrammar Desktop

A simple, Apple-inspired standalone Rust (Tauri v2) desktop application for downloading photos, reels, or both from an Instagram account.

## Features

- **Native Desktop Window (Rust + Tauri v2)**: Lightweight native WebView2 window — no browser tabs and no Command Prompt popup.
- **Apple-Inspired Minimalist UI (`DM Sans`)**: Airy light/dark appearance using the `DM Sans` typeface and custom vector button icons.
- **Automatic `instaloader` Update Check on Launch**: Every time the app opens, the Rust backend checks PyPI for a newer `instaloader` release and updates its managed local environment automatically (`%LOCALAPPDATA%\InstagrammarDesktop\venv`).
- **Organized Output & Auto WebP → JPG**: Saves files inside `Downloads/<username>/<username>_...` using parallel workers, automatically converting any `.webp` images to `.jpg`.
- **Real Total Progress Bar**: Displays `X / Y` progress, completion percentage, elapsed time, and ETA.

## Launch & Build

Double-click **`Instagrammar.exe`** in this folder to open the desktop app directly (no Command Prompt popup). Keep `WebView2Loader.dll` and the `engine/` folder in the same directory alongside `Instagrammar.exe`.

To rebuild from source:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_release.ps1
```
