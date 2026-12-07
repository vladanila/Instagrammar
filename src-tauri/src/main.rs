#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod python_env;
mod updater;

use python_env::{
    check_and_update_instaloader_impl, configure_hidden_command, ensure_managed_python,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::path::PathBuf;
use std::process::{Output, Stdio};
use std::sync::Arc;
use tauri::{AppHandle, Emitter, State};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{ChildStdin, Command};
use tokio::sync::Mutex;
use updater::InstaloaderStatusEvent;

struct AppState {
    env_lock: Mutex<()>,
    active_stdin: Arc<Mutex<Option<ChildStdin>>>,
    is_downloading: Arc<Mutex<bool>>,
}

fn parse_worker_json(out: &Output, label: &str) -> Result<Value, String> {
    let stdout = String::from_utf8_lossy(&out.stdout);
    for line in stdout.lines().rev() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        if let Ok(parsed) = serde_json::from_str::<Value>(trimmed) {
            return Ok(parsed);
        }
    }
    let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
    if !stderr.is_empty() {
        return Err(format!("{label}: {stderr}"));
    }
    Err(format!("Invalid {label} response."))
}

#[derive(Debug, Serialize, Deserialize)]
struct AppInfoResponse {
    downloads_dir: String,
    sessions: Vec<String>,
    instaloader_version: String,
}

#[tauri::command]
async fn get_app_info(
    app: AppHandle,
    state: State<'_, AppState>,
) -> Result<AppInfoResponse, String> {
    let (venv_py, engine_dir) = ensure_managed_python(&app, &state.env_lock).await?;
    let worker = engine_dir.join("worker.py");

    let mut cmd = Command::new(&venv_py);
    cmd.arg(&worker).arg("info");
    configure_hidden_command(&mut cmd);
    let out = cmd
        .output()
        .await
        .map_err(|e| format!("Failed starting worker: {e}"))?;

    let parsed = parse_worker_json(&out, "worker")?;
    if parsed.get("ok").and_then(|v| v.as_bool()) != Some(true) {
        let err = parsed
            .get("error")
            .and_then(|v| v.as_str())
            .unwrap_or("Worker failed");
        return Err(err.to_string());
    }

    Ok(AppInfoResponse {
        downloads_dir: parsed["downloads_dir"].as_str().unwrap_or("").to_string(),
        sessions: parsed["sessions"]
            .as_array()
            .map(|arr| {
                arr.iter()
                    .filter_map(|v| v.as_str().map(|s| s.to_string()))
                    .collect()
            })
            .unwrap_or_default(),
        instaloader_version: parsed["instaloader_version"]
            .as_str()
            .unwrap_or("unknown")
            .to_string(),
    })
}

#[tauri::command]
async fn check_and_update_instaloader(
    app: AppHandle,
    state: State<'_, AppState>,
) -> Result<InstaloaderStatusEvent, String> {
    if *state.is_downloading.lock().await {
        return Err("Finish or stop the active download before updating instaloader.".to_string());
    }
    check_and_update_instaloader_impl(&app, &state.env_lock, &state.is_downloading).await
}

#[tauri::command]
async fn check_profile(
    app: AppHandle,
    state: State<'_, AppState>,
    username: String,
    session_username: Option<String>,
) -> Result<Value, String> {
    let (venv_py, engine_dir) = ensure_managed_python(&app, &state.env_lock).await?;
    let worker = engine_dir.join("worker.py");

    let mut cmd = Command::new(&venv_py);
    cmd.arg(&worker)
        .arg("check-profile")
        .arg("--username")
        .arg(&username);
    if let Some(sess) = session_username.filter(|s| !s.trim().is_empty()) {
        cmd.arg("--session").arg(sess);
    }
    configure_hidden_command(&mut cmd);

    let out = cmd
        .output()
        .await
        .map_err(|e| format!("Profile lookup failed: {e}"))?;
    let parsed = parse_worker_json(&out, "profile lookup")?;
    if parsed.get("ok").and_then(|v| v.as_bool()) != Some(true) {
        let err = parsed
            .get("error")
            .and_then(|v| v.as_str())
            .unwrap_or("Could not look up profile.");
        return Err(err.to_string());
    }
    Ok(parsed["profile"].clone())
}

#[tauri::command]
async fn login_session(
    app: AppHandle,
    state: State<'_, AppState>,
    username: String,
    password: String,
    two_factor_code: Option<String>,
) -> Result<Value, String> {
    let (venv_py, engine_dir) = ensure_managed_python(&app, &state.env_lock).await?;
    let worker = engine_dir.join("worker.py");

    let mut cmd = Command::new(&venv_py);
    cmd.arg(&worker)
        .arg("login")
        .arg("--username")
        .arg(&username)
        .arg("--password")
        .arg(&password);
    if let Some(code) = two_factor_code.filter(|c| !c.trim().is_empty()) {
        cmd.arg("--two-factor").arg(code);
    }
    configure_hidden_command(&mut cmd);

    let out = cmd
        .output()
        .await
        .map_err(|e| format!("Login request failed: {e}"))?;
    let parsed = parse_worker_json(&out, "login")?;
    if parsed.get("ok").and_then(|v| v.as_bool()) != Some(true) {
        let err = parsed
            .get("error")
            .and_then(|v| v.as_str())
            .unwrap_or("Login failed.");
        return Err(err.to_string());
    }
    Ok(parsed)
}

#[tauri::command]
async fn start_download(
    app: AppHandle,
    state: State<'_, AppState>,
    username: String,
    media_type: String,
    max_items: Option<u32>,
    max_workers: Option<u32>,
    session_username: Option<String>,
) -> Result<(), String> {
    {
        let mut active = state.is_downloading.lock().await;
        if *active {
            return Err("A download is already in progress.".to_string());
        }
        *active = true;
    }

    let (venv_py, engine_dir) = match ensure_managed_python(&app, &state.env_lock).await {
        Ok(res) => res,
        Err(err) => {
            *state.is_downloading.lock().await = false;
            return Err(err);
        }
    };
    let worker = engine_dir.join("worker.py");

    let mut cmd = Command::new(&venv_py);
    cmd.arg(&worker)
        .arg("download")
        .arg("--username")
        .arg(&username)
        .arg("--media-type")
        .arg(&media_type)
        .arg("--max-workers")
        .arg(max_workers.unwrap_or(6).to_string());
    if let Some(limit) = max_items {
        cmd.arg("--max-items").arg(limit.to_string());
    }
    if let Some(sess) = session_username.filter(|s| !s.trim().is_empty()) {
        cmd.arg("--session").arg(sess);
    }
    cmd.stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    configure_hidden_command(&mut cmd);

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(err) => {
            *state.is_downloading.lock().await = false;
            return Err(format!("Could not launch download worker: {err}"));
        }
    };

    let child_stdin = child.stdin.take();
    *state.active_stdin.lock().await = child_stdin;

    let stdout = child.stdout.take();
    let stderr = child.stderr.take();
    let app_clone = app.clone();
    let stdin_ref = Arc::clone(&state.active_stdin);
    let downloading_ref = Arc::clone(&state.is_downloading);

    tokio::spawn(async move {
        let mut emitted_any = false;
        if let Some(out) = stdout {
            let mut lines = BufReader::new(out).lines();
            while let Ok(Some(line)) = lines.next_line().await {
                if let Ok(parsed) = serde_json::from_str::<Value>(line.trim()) {
                    emitted_any = true;
                    let _ = app_clone.emit("download-progress", parsed);
                }
            }
        }
        let status = child.wait().await;
        if !emitted_any {
            if let Some(err_stream) = stderr {
                let mut err_lines = BufReader::new(err_stream).lines();
                let mut collected = Vec::new();
                while let Ok(Some(line)) = err_lines.next_line().await {
                    collected.push(line);
                }
                let msg = if collected.is_empty() {
                    format!("Worker exited unexpectedly ({status:?}).")
                } else {
                    collected.join("\n")
                };
                let _ = app_clone.emit(
                    "download-progress",
                    serde_json::json!({"event": "error", "error": msg}),
                );
            }
        }
        *stdin_ref.lock().await = None;
        *downloading_ref.lock().await = false;
    });

    Ok(())
}

#[tauri::command]
async fn cancel_download(state: State<'_, AppState>) -> Result<(), String> {
    let mut guard = state.active_stdin.lock().await;
    if let Some(stdin) = guard.as_mut() {
        let _ = stdin.write_all(b"cancel\n").await;
        let _ = stdin.flush().await;
    }
    Ok(())
}

#[tauri::command]
async fn open_folder(folder_path: Option<String>) -> Result<(), String> {
    let base_downloads = dirs::download_dir()
        .ok_or_else(|| "Could not determine Downloads folder.".to_string())?;
    let target = match folder_path.filter(|s| !s.trim().is_empty()) {
        Some(raw) => {
            let cand = PathBuf::from(&raw);
            let canon_base = std::fs::canonicalize(&base_downloads).unwrap_or(base_downloads.clone());
            if let Ok(canon_cand) = std::fs::canonicalize(&cand) {
                if canon_cand != canon_base && !canon_cand.starts_with(&canon_base) {
                    return Err("Access denied outside Downloads folder.".to_string());
                }
                canon_cand
            } else if cand.starts_with(&base_downloads) {
                let _ = std::fs::create_dir_all(&cand);
                cand
            } else {
                return Err("Invalid target folder.".to_string());
            }
        }
        None => {
            let _ = std::fs::create_dir_all(&base_downloads);
            base_downloads
        }
    };

    #[cfg(windows)]
    {
        std::process::Command::new("explorer")
            .arg(&target)
            .spawn()
            .map_err(|e| format!("Failed opening Explorer: {e}"))?;
    }
    #[cfg(target_os = "macos")]
    {
        std::process::Command::new("open")
            .arg(&target)
            .spawn()
            .map_err(|e| format!("Failed opening Finder: {e}"))?;
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        std::process::Command::new("xdg-open")
            .arg(&target)
            .spawn()
            .map_err(|e| format!("Failed opening file manager: {e}"))?;
    }

    Ok(())
}

fn main() {
    tauri::Builder::default()
        .manage(AppState {
            env_lock: Mutex::new(()),
            active_stdin: Arc::new(Mutex::new(None)),
            is_downloading: Arc::new(Mutex::new(false)),
        })
        .invoke_handler(tauri::generate_handler![
            get_app_info,
            check_and_update_instaloader,
            check_profile,
            login_session,
            start_download,
            cancel_download,
            open_folder,
        ])
        .run(tauri::generate_context!())
        .expect("error while running Instagrammar Desktop");
}
