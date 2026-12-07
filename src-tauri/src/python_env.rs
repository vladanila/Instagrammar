//! Managed Python environment discovery, bootstrapping, and `instaloader` auto-updates.

use crate::updater::{fetch_latest_instaloader_version, is_newer_version, InstaloaderStatusEvent};
use std::path::{Path, PathBuf};
use tauri::{AppHandle, Emitter, Manager};
use tokio::process::Command;
use tokio::sync::Mutex;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// Apply UTF-8 and hidden-window flags so child Python/pip processes never crash on cp1252 or flash consoles.
pub fn configure_hidden_command(cmd: &mut Command) {
    cmd.env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8:replace");
    #[cfg(windows)]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
}

/// Locate the bundled `engine/` directory across dev builds and packaged releases.
pub fn resolve_engine_dir(app: &AppHandle) -> Result<PathBuf, String> {
    let mut candidates: Vec<PathBuf> = Vec::new();

    if let Ok(res_dir) = app.path().resource_dir() {
        candidates.push(res_dir.join("engine"));
        candidates.push(res_dir.join("_up_").join("engine"));
        candidates.push(res_dir);
    }

    if let Ok(exe_path) = std::env::current_exe() {
        if let Some(exe_dir) = exe_path.parent() {
            candidates.push(exe_dir.join("engine"));
            if let Some(p1) = exe_dir.parent() {
                candidates.push(p1.join("engine"));
                if let Some(p2) = p1.parent() {
                    candidates.push(p2.join("engine"));
                }
            }
        }
    }

    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.join("engine"));
        if let Some(parent) = cwd.parent() {
            candidates.push(parent.join("engine"));
        }
    }

    for cand in candidates {
        if cand.join("worker.py").is_file() {
            return Ok(cand);
        }
    }

    Err("Could not locate the Instagrammar engine/worker.py directory.".to_string())
}

fn app_venv_dir() -> Result<PathBuf, String> {
    let base = dirs::data_local_dir()
        .ok_or_else(|| "Unable to resolve local application data directory.".to_string())?;
    Ok(base.join("InstagrammarDesktop").join("venv"))
}

fn venv_python_path(venv_dir: &Path) -> PathBuf {
    #[cfg(windows)]
    {
        venv_dir.join("Scripts").join("python.exe")
    }
    #[cfg(not(windows))]
    {
        venv_dir.join("bin").join("python")
    }
}

async fn python_version_ok(python_exe: &Path) -> bool {
    let mut cmd = Command::new(python_exe);
    cmd.args(["-c", "import sys, pip; assert sys.version_info >= (3, 9)"]);
    configure_hidden_command(&mut cmd);
    match cmd.output().await {
        Ok(out) => out.status.success(),
        Err(_) => false,
    }
}

async fn find_host_python() -> Result<PathBuf, String> {
    let mut candidates: Vec<(String, Vec<&str>)> = Vec::new();

    #[cfg(windows)]
    {
        if let Ok(local_app) = std::env::var("LOCALAPPDATA") {
            let py_base = PathBuf::from(local_app).join("Programs").join("Python");
            if let Ok(entries) = std::fs::read_dir(py_base) {
                for entry in entries.flatten() {
                    let exe = entry.path().join("python.exe");
                    if exe.is_file() {
                        candidates.push((exe.to_string_lossy().to_string(), vec![]));
                    }
                }
            }
        }
        if let Ok(prog_files) = std::env::var("ProgramFiles") {
            if let Ok(entries) = std::fs::read_dir(prog_files) {
                for entry in entries.flatten() {
                    let name = entry.file_name().to_string_lossy().to_ascii_lowercase();
                    if name.starts_with("python3") {
                        let exe = entry.path().join("python.exe");
                        if exe.is_file() {
                            candidates.push((exe.to_string_lossy().to_string(), vec![]));
                        }
                    }
                }
            }
        }
        candidates.push(("py".to_string(), vec!["-3"]));
        candidates.push(("python".to_string(), vec![]));
    }

    #[cfg(not(windows))]
    {
        candidates.push(("python3".to_string(), vec![]));
        candidates.push(("python".to_string(), vec![]));
    }

    for (prog, prefix_args) in candidates {
        let mut cmd = Command::new(&prog);
        for arg in &prefix_args {
            cmd.arg(arg);
        }
        cmd.args([
            "-c",
            "import sys; assert sys.version_info >= (3, 9); print(sys.executable)",
        ]);
        configure_hidden_command(&mut cmd);
        if let Ok(out) = cmd.output().await {
            if out.status.success() {
                let exe_str = String::from_utf8_lossy(&out.stdout).trim().to_string();
                let exe_path = PathBuf::from(&exe_str);
                if exe_path.is_file() {
                    return Ok(exe_path);
                }
            }
        }
    }

    Err("Python 3.9+ was not found on this PC. Install Python 3.10+ from python.org.".to_string())
}

async fn read_installed_instaloader_version(python_exe: &Path) -> Option<String> {
    let mut cmd = Command::new(python_exe);
    cmd.args([
        "-c",
        "import instaloader, PIL; print(instaloader.__version__)",
    ]);
    configure_hidden_command(&mut cmd);
    let out = cmd.output().await.ok()?;
    if !out.status.success() {
        return None;
    }
    let ver = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if ver.is_empty() {
        None
    } else {
        Some(ver)
    }
}

/// Ensure the dedicated managed venv exists and has `instaloader` + `Pillow` installed.
pub async fn ensure_managed_python(
    app: &AppHandle,
    env_lock: &Mutex<()>,
) -> Result<(PathBuf, PathBuf), String> {
    let _guard = env_lock.lock().await;
    let engine_dir = resolve_engine_dir(app)?;
    let req_path = engine_dir.join("requirements.txt");
    let venv_dir = app_venv_dir()?;
    let venv_py = venv_python_path(&venv_dir);

    if venv_py.is_file() {
        if python_version_ok(&venv_py).await {
            if read_installed_instaloader_version(&venv_py).await.is_some() {
                return Ok((venv_py, engine_dir));
            }
        } else {
            let _ = std::fs::remove_dir_all(&venv_dir);
        }
    }

    if !venv_py.is_file() {
        if let Some(parent) = venv_dir.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("Failed creating app data directory: {e}"))?;
        }
        let host_py = find_host_python().await?;
        let mut venv_cmd = Command::new(&host_py);
        venv_cmd.arg("-m").arg("venv").arg(&venv_dir);
        configure_hidden_command(&mut venv_cmd);
        let venv_out = venv_cmd
            .output()
            .await
            .map_err(|e| format!("Failed creating Python environment: {e}"))?;
        if !venv_out.status.success() {
            let err = String::from_utf8_lossy(&venv_out.stderr);
            return Err(format!("Failed initializing environment: {err}"));
        }
    }

    let mut pip_cmd = Command::new(&venv_py);
    pip_cmd
        .args(["-m", "pip", "install", "--disable-pip-version-check", "-r"])
        .arg(&req_path);
    configure_hidden_command(&mut pip_cmd);
    let pip_out = pip_cmd
        .output()
        .await
        .map_err(|e| format!("Failed running pip install: {e}"))?;
    if !pip_out.status.success() {
        let err = String::from_utf8_lossy(&pip_out.stderr);
        return Err(format!("Failed installing dependencies: {err}"));
    }

    Ok((venv_py, engine_dir))
}

/// Check installed `instaloader` against PyPI on startup and upgrade automatically if outdated.
pub async fn check_and_update_instaloader_impl(
    app: &AppHandle,
    env_lock: &Mutex<()>,
    is_downloading: &Mutex<bool>,
) -> Result<InstaloaderStatusEvent, String> {
    let emit_status = |ev: &InstaloaderStatusEvent| {
        let _ = app.emit("instaloader-status", ev.clone());
    };

    emit_status(&InstaloaderStatusEvent {
        state: "checking".to_string(),
        installed: None,
        latest: None,
        message: "Checking instaloader...".to_string(),
    });

    let (venv_py, _engine_dir) = ensure_managed_python(app, env_lock).await?;
    let installed = read_installed_instaloader_version(&venv_py)
        .await
        .ok_or_else(|| "instaloader is missing after environment setup.".to_string())?;

    let latest = match fetch_latest_instaloader_version().await {
        Ok(ver) => ver,
        Err(_) => {
            let ev = InstaloaderStatusEvent {
                state: "offline".to_string(),
                installed: Some(installed.clone()),
                latest: None,
                message: format!("instaloader {installed} • Offline mode"),
            };
            emit_status(&ev);
            return Ok(ev);
        }
    };

    if is_newer_version(&installed, &latest) {
        if *is_downloading.lock().await {
            let ev = InstaloaderStatusEvent {
                state: "error".to_string(),
                installed: Some(installed.clone()),
                latest: Some(latest),
                message: format!("instaloader {installed} • Update deferred while downloading"),
            };
            emit_status(&ev);
            return Ok(ev);
        }

        emit_status(&InstaloaderStatusEvent {
            state: "updating".to_string(),
            installed: Some(installed.clone()),
            latest: Some(latest.clone()),
            message: format!("Updating instaloader {installed} → {latest}..."),
        });

        let _guard = env_lock.lock().await;
        if *is_downloading.lock().await {
            let ev = InstaloaderStatusEvent {
                state: "error".to_string(),
                installed: Some(installed.clone()),
                latest: Some(latest),
                message: format!("instaloader {installed} • Update deferred while downloading"),
            };
            emit_status(&ev);
            return Ok(ev);
        }
        let mut up_cmd = Command::new(&venv_py);
        up_cmd.args([
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--upgrade",
            "instaloader",
        ]);
        configure_hidden_command(&mut up_cmd);
        let out = up_cmd
            .output()
            .await
            .map_err(|e| format!("Failed updating instaloader: {e}"))?;

        if !out.status.success() {
            let ev = InstaloaderStatusEvent {
                state: "error".to_string(),
                installed: Some(installed.clone()),
                latest: Some(latest),
                message: format!("Update failed; using instaloader {installed}"),
            };
            emit_status(&ev);
            return Ok(ev);
        }

        let updated_ver = read_installed_instaloader_version(&venv_py)
            .await
            .unwrap_or(latest.clone());
        let ev = InstaloaderStatusEvent {
            state: "updated".to_string(),
            installed: Some(updated_ver.clone()),
            latest: Some(latest),
            message: format!("Updated to instaloader {updated_ver}"),
        };
        emit_status(&ev);
        return Ok(ev);
    }

    let ev = InstaloaderStatusEvent {
        state: "up_to_date".to_string(),
        installed: Some(installed.clone()),
        latest: Some(latest),
        message: format!("instaloader {installed} • Up to date"),
    };
    emit_status(&ev);
    Ok(ev)
}
