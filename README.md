<div align="center">
  <img src="src-tauri/icons/icon.png" alt="Instagrammar Icon" width="88" height="88" />
  <h1>Instagrammar</h1>
  <p>A clean, standalone desktop application built with <strong>Rust</strong> (<strong>Tauri v2</strong>) and <strong>Instaloader</strong> for downloading photos, reels, or both from Instagram accounts.</p>
</div>

## Download

Download the latest installers for **Windows**, **macOS**, and **Linux** from the **[Releases page](https://github.com/vladanila/Instagrammar/releases/latest)**:

- **Windows**: `Instagrammar_<version>_x64-setup.exe` or `Instagrammar_<version>_x64_en-US.msi`
- **macOS**: `Instagrammar_<version>_universal.dmg` (Apple Silicon & Intel)
- **Linux**: `.AppImage`, `.deb`, or `.rpm`

> **Note:** Instagrammar manages its own isolated Python virtual environment (`InstagrammarDesktop/venv` in your local app data directory) and automatically installs and updates `instaloader` and `Pillow`. Make sure **Python 3.9+** (3.10+ recommended) is installed on your machine.

## Features

- **Native Tauri v2 Desktop App**: Lightweight WebView window with no browser tabs or Command Prompt popups.
- **Minimalist Light & Dark UI (`DM Sans`)**: Bundled `DM Sans` typography, custom vector icons, theme toggle, and an in-app media preview modal.
- **Account Lookup & Session Support**: Accepts `@handles`, usernames, or `instagram.com/<username>` URLs, previews profile details before downloading, and supports optional local Instaloader login (including 2FA).
- **Flexible Media Filters & Parallel Workers**: Download **Photos**, **Reels**, or **Both** with configurable parallel workers (`2`–`12`) and an optional maximum item limit.
- **Organized Output & Auto WebP → JPG**: Saves files to `Downloads/<username>/<username>_...`, automatically converts `.webp` images to `.jpg`, and displays live `X / Y` progress, elapsed time, ETA, and logs.
- **Automatic `instaloader` Updates**: Checks PyPI on startup and upgrades `instaloader` inside the managed local environment when a newer release is available.

## Building from Source

### Prerequisites
- [Rust](https://www.rust-lang.org/tools/install) (stable toolchain)
- [Python 3.9+](https://www.python.org/downloads/) (`instaloader>=4.16`, `Pillow>=10.0`)
- Platform WebView dependencies (WebView2 on Windows, WebKit on macOS, or `libwebkit2gtk-4.1-dev` on Linux)

### Clone & Run Tests
```powershell
git clone https://github.com/vladanila/Instagrammar.git
cd Instagrammar

# Python engine unit tests
pip install -r engine/requirements.txt
python -m unittest discover -s engine -p "test_*.py" -v

# Rust backend tests
cd src-tauri
cargo test --locked
```

### Build Standalone Windows App
Builds `Instagrammar.exe` (with `WebView2Loader.dll` when using the GNU toolchain) directly in the project root alongside `engine/`:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_release.ps1
```

### Build Platform Installers
Using the Tauri v2 CLI (`npx @tauri-apps/cli@2 build` or `cargo tauri build`):

```bash
npx @tauri-apps/cli@2 build
```

Pushing a version tag (for example `v1.0.0`) triggers [`.github/workflows/release.yml`](.github/workflows/release.yml) to build and publish release installers for Windows, macOS, and Linux automatically.

## Repository Structure

- **`src-tauri/`**: Rust + Tauri v2 backend, managed Python venv bootstrapper (`python_env.rs`), and PyPI `instaloader` updater (`updater.rs`).
- **`engine/`**: Python worker CLI (`worker.py`), downloader service (`downloader.py`), path/WebP helpers (`utils.py`), and unit tests (`test_worker.py`).
- **`ui/`**: Static frontend (`index.html`, `app.js`, `styles.css`, and bundled `DM Sans` fonts).
- **`build_release.ps1`**: Windows standalone release build script.

## License

MIT License — see [LICENSE](LICENSE).
