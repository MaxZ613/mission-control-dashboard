//! Mission Control desktop shell. The app owns the backend: it picks a loopback port, starts the venv Python in a
//! Windows job object, waits for `/api/health`, and stops it gracefully on every exit path (plan §7, brief S).
//!
//! Commands for the frontend: `get_api_base`, `backend_status`, `restart_backend`; event `backend-exited`.
//! Stage 3 A3: `sign_request` and `verify_response` for the agents API (the webview never holds the app secret).
//! Stage 3 A4: the notification plugin. The webview decides and words every toast (fixed text, `src/alerts/`); this side
//! only registers the plugin and, when the user clicks a toast, brings the window up the way a second launch does.
//! Stage 4 B5: `open_desktop_session` (the webview passes a desktop id only; Rust checks it, detects the handler, builds
//! the one fixed link and opens it: `session.rs`).
//! Stage 4 B1: `presence_status`, `presence_enroll`, `presence_sign` (Windows Hello; `presence.rs`).

mod config;
mod job;
mod launcher;
mod logcopy;
mod presence;
mod ready;
mod session;
mod signing;
mod supervisor;

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use supervisor::{Supervisor, Timing};
use tauri::{Emitter, Manager, RunEvent, State};
use tauri_plugin_notification::NotificationExt;

pub(crate) const CREATE_NO_WINDOW: u32 = 0x0800_0000;
#[cfg(windows)]
pub(crate) const CREATE_SUSPENDED: u32 = 0x0000_0004;

type Shared<'a> = State<'a, Arc<Supervisor>>;

/// The backend's base URL (`http://127.0.0.1:<port>`), once `/api/health` answered 200. Waits while it starts.
#[tauri::command]
async fn get_api_base(supervisor: Shared<'_>) -> Result<String, String> {
    let supervisor = supervisor.inner().clone();
    tauri::async_runtime::spawn_blocking(move || supervisor.wait_base()).await.map_err(|e| e.to_string())?
}

/// `"starting"`, `"running"` or `"exited"`.
#[tauri::command]
fn backend_status(supervisor: Shared<'_>) -> &'static str {
    supervisor.status().as_str()
}

/// Stops the backend gracefully, starts a new one on a new port and resolves like `get_api_base`.
#[tauri::command]
async fn restart_backend(supervisor: Shared<'_>) -> Result<String, String> {
    let supervisor = supervisor.inner().clone();
    tauri::async_runtime::spawn_blocking(move || supervisor.restart()).await.map_err(|e| e.to_string())?
}

/// The `X-MC-Auth` value for one agents API request (method, raw path with its query, hex sha256 of the body). The key
/// stays in Rust; an error is a fixed text (no path, no byte of the file).
#[tauri::command]
fn sign_request(signer: State<'_, signing::AppSigner>, method: String, path: String, body_sha256_hex: String) -> Result<String, String> {
    signer.sign(&method, &path, &body_sha256_hex).map_err(|e| e.as_str().to_string())
}

/// True only when `proof` is the server's `X-MC-Auth-Response` for the request with `nonce`, this status and body hash.
#[tauri::command]
fn verify_response(signer: State<'_, signing::AppSigner>, nonce: String, status: u16, body_sha256_hex: String, proof: String) -> bool {
    signer.verify(&nonce, status, &body_sha256_hex, &proof)
}

/// B5: open a Claude desktop session from its `desktop_id`: `"opened"`, `"unsupported"` (no handler, a classic
/// handler's exe is gone, or the opener refused) or `"invalid"` (the id failed the store's rule; nothing was read or
/// opened). Off the main thread (the association lookup, a registry read and the OS opener).
#[tauri::command]
async fn open_desktop_session<R: tauri::Runtime>(app: tauri::AppHandle<R>, desktop_id: String) -> Result<&'static str, String> {
    tauri::async_runtime::spawn_blocking(move || {
        session::open_session(&desktop_id, &session::SystemRegistry, &|path| path.is_file(), &session::PluginOpener(app))
            .as_str()
    })
    .await
    .map_err(|e| e.to_string())
}

/// A second launch brings the first window forward (it may be minimized or hidden) instead of starting another app.
/// A4: a click on one of the app's toasts takes the same path.
fn focus_main_window<R: tauri::Runtime>(app: &tauri::AppHandle<R>) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

/// `DASHBOARD_MULTI_INSTANCE=1` lets several copies run side by side (the test harness and parallel work sessions
/// start many debug and release exes at once). The lock is per app identifier, so without it one copy blocks the rest
/// (also `pnpm tauri dev` while the installed app is open: the dev exe would exit and focus the installed window).
/// Honoured in release builds on purpose; two copies share backend.log and the window-state file.
#[cfg(windows)]
fn single_instance_enabled() -> bool {
    std::env::var("DASHBOARD_MULTI_INSTANCE").map_or(true, |v| v != "1")
}

/// A click on the toast itself (the plugin's `tap`), as opposed to an action button (stage 4a) or a dismissal.
fn is_toast_click(action_id: &str) -> bool {
    action_id == "tap"
}

/// HC-app: whose name Windows gives this copy's toasts, by the rule tauri-plugin-notification 2.8 uses (its desktop.rs
/// `build`): the app's own AppUserModelID (`identifier`, which the NSIS installer puts on its shortcuts) unless the
/// exe's folder ends in `target\debug` or `target\release`; a build-folder copy's toasts are sent as Windows
/// PowerShell's (notify-rust's fallback), so Windows does not hand a click on them to this app. `"app"` or
/// `"build-folder"`; elsewhere than Windows always `"app"`. "app" only says the toasts carry the app's id: a copy that
/// no installer registered (a `--target <triple>` build, a custom CARGO_TARGET_DIR, a copied exe) has no Start-menu
/// shortcut with that id, so its clicks may not arrive either; only the installed app is known to work.
fn toast_identity_for(exe_dir: &str) -> &'static str {
    let sep = std::path::MAIN_SEPARATOR;
    let in_target = |profile: &str| exe_dir.ends_with(&format!("{sep}target{sep}{profile}"));
    if cfg!(windows) && (in_target("debug") || in_target("release")) {
        "build-folder"
    } else {
        "app"
    }
}

/// B1: the presence commands. Async and off the main thread (a Hello dialog can stay open for a minute). The collector's
/// fingerprint is read through server.py with the app's signer, at the Supervisor's current base.
fn presence_collector<R: tauri::Runtime>(app: &tauri::AppHandle<R>) -> Result<u16, presence::PresenceError> {
    let supervisor = app.try_state::<Arc<Supervisor>>().ok_or(presence::PresenceError::Failed)?;
    let base = supervisor.inner().wait_base().map_err(|_| presence::PresenceError::Failed)?;
    presence::loopback_port(&base).ok_or(presence::PresenceError::Failed)
}

async fn presence_blocking<R: tauri::Runtime, T: Send + 'static>(
    app: tauri::AppHandle<R>,
    call: impl FnOnce(&tauri::AppHandle<R>) -> Result<T, presence::PresenceError> + Send + 'static,
) -> Result<T, String> {
    tauri::async_runtime::spawn_blocking(move || call(&app))
        .await
        .map_err(|_| presence::PresenceError::Failed.as_str().to_string())?
        .map_err(|e| e.as_str().to_string())
}

#[tauri::command]
async fn presence_status<R: tauri::Runtime>(app: tauri::AppHandle<R>) -> Result<presence::Status, String> {
    presence_blocking(app, |app| {
        let port = presence_collector(app)?;
        let signer = app.state::<signing::AppSigner>();
        presence::status(&presence::WindowsHello, &presence::ServerKey { port, signer: signer.inner() })
    })
    .await
}

#[tauri::command]
async fn presence_enroll<R: tauri::Runtime>(app: tauri::AppHandle<R>) -> Result<presence::Enrolled, String> {
    presence_blocking(app, |_| presence::HELLO_GATE.run(|| presence::enroll(&presence::WindowsHello))).await
}

#[tauri::command]
async fn presence_sign<R: tauri::Runtime>(app: tauri::AppHandle<R>, purpose: String, message_b64: String) -> Result<presence::Signed, String> {
    presence_blocking(app, move |app| {
        if !presence::purpose_allowed(&purpose) {
            return Err(presence::PresenceError::Failed); // before reaching the backend
        }
        // the port first: waiting for a restarting backend never holds the Hello gate (second review R2-7)
        let port = presence_collector(app)?;
        presence::HELLO_GATE.run(|| {
            let signer = app.state::<signing::AppSigner>();
            presence::sign(&presence::WindowsHello, &presence::ServerKey { port, signer: signer.inner() }, &purpose, &message_b64)
        })
    })
    .await
}

/// The webview's note in Settings → Notifications (a build-folder copy's toasts can't be clicked open).
#[tauri::command]
fn toast_identity() -> &'static str {
    let exe = tauri::utils::platform::current_exe().ok();
    let dir = exe.as_deref().and_then(std::path::Path::parent).map(|d| d.display().to_string());
    dir.as_deref().map_or("app", toast_identity_for)
}

pub fn run() {
    let exiting = Arc::new(AtomicBool::new(false));
    let builder = tauri::Builder::default();
    // First, so a second launch exits in this plugin's setup, before the backend is started (plan §7).
    #[cfg(windows)]
    let builder = if single_instance_enabled() {
        builder.plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| focus_main_window(app)))
    } else {
        builder
    };
    let app = builder
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_notification::init())
        // Everything but DECORATIONS: the plugin would restore the saved "decorated" flag over the config's
        // `decorations: false` (the custom title bar), so a window saved with a native caption would get both.
        .plugin(
            tauri_plugin_window_state::Builder::default()
                .with_state_flags(tauri_plugin_window_state::StateFlags::all() & !tauri_plugin_window_state::StateFlags::DECORATIONS)
                .build(),
        )
        .manage(signing::AppSigner::from_env())
        .invoke_handler(tauri::generate_handler![get_api_base, backend_status, restart_backend, sign_request, verify_response, open_desktop_session, toast_identity, presence_status, presence_enroll, presence_sign])
        .setup(|app| {
            // A4: a click on a toast (`tap`) shows, unminimizes and focuses the window; the webview's own listener then
            // opens the Agents page. Registered first, so every toast this app shows reports its click.
            let clicked = app.handle().clone();
            // a click handler that can't be registered costs the click, never the app
            if let Err(error) = app.notification().on_action(move |action| {
                if is_toast_click(action.action_id()) {
                    focus_main_window(&clicked);
                }
            }) {
                eprintln!("toast clicks unavailable: {error}");
            }
            let log_file = app.path().app_log_dir().ok().map(|dir| dir.join("backend.log"));
            let dev_url = app.config().build.dev_url.as_ref().map(ToString::to_string);
            let launcher = launcher::RealLauncher::new(log_file.as_deref(), dev_url, cfg!(debug_assertions), tauri::is_dev());
            let handle = app.handle().clone();
            let on_exit = Box::new(move |code: Option<i32>| {
                let _ = handle.emit("backend-exited", serde_json::json!({ "code": code }));
            });
            let supervisor = Supervisor::new(Arc::new(launcher), Timing::default(), on_exit);
            app.manage(supervisor.clone());
            // Starting takes seconds; the window must not wait for it (`get_api_base` waits instead).
            std::thread::spawn(move || {
                let _ = supervisor.start();
            });
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building Mission Control");

    app.run(move |handle, event| match event {
        // Window closed, Alt+F4, or `exit()`: stop the backend (stdin EOF, up to 4 s, then the job), then really exit.
        // Closing the last window ends in ExitRequested, so this covers the window's CloseRequested too.
        RunEvent::ExitRequested { api, code, .. } => {
            if !exiting.swap(true, Ordering::SeqCst) {
                api.prevent_exit();
                let supervisor = handle.state::<Arc<Supervisor>>().inner().clone();
                let handle = handle.clone();
                std::thread::spawn(move || {
                    supervisor.shutdown();
                    handle.exit(code.unwrap_or(0));
                });
            }
        }
        // Safety net (idempotent): any other way out of the event loop.
        RunEvent::Exit => {
            // Bounded: a graceful stop in progress (a restart) holds the lifecycle lock, and the kill-on-close job
            // ends the backend with the process anyway, so the exit never waits more than this for it.
            // Idempotent and instant when the ExitRequested thread already stopped the backend; if a second close
            // arrives while that thread is still stopping it, this waits at most 5 s and the job ends the rest.
            if let Some(supervisor) = handle.try_state::<Arc<Supervisor>>() {
                supervisor.inner().shutdown_within(std::time::Duration::from_secs(5));
            }
            exiting.store(true, Ordering::SeqCst);
        }
        _ => {}
    });
}

#[cfg(test)]
mod tests {
    #[test]
    fn only_a_click_on_the_toast_itself_brings_the_window_up() {
        assert!(super::is_toast_click("tap"));
        for other in ["", "dismiss", "approve", "deny", "TAP"] {
            assert!(!super::is_toast_click(other), "{other}");
        }
    }

    #[test]
    #[cfg(windows)]
    fn a_copy_in_a_cargo_build_folder_sends_its_toasts_as_powershell_and_an_installed_one_as_itself() {
        use super::toast_identity_for as id;
        for dir in [r"C:\repo\frontend\src-tauri\target\release", r"C:\repo\frontend\src-tauri\target\debug", r"D:\x\target\release"] {
            assert_eq!(id(dir), "build-folder", "{dir}");
        }
        for dir in [
            r"C:\Users\someone\AppData\Local\Mission Control",
            r"C:\Program Files\Mission Control",
            r"C:\repo\target\release\copy",
            r"C:\repo\mytarget\release",
            r"C:\repo\target\releases",
            "",
        ] {
            assert_eq!(id(dir), "app", "{dir}");
        }
    }

    #[test]
    #[cfg(not(windows))]
    fn elsewhere_than_windows_every_copy_sends_its_toasts_as_itself() {
        assert_eq!(super::toast_identity_for("/repo/frontend/src-tauri/target/release"), "app");
    }
}

#[cfg(test)]
pub(crate) mod test_support {
    use std::path::{Path, PathBuf};

    pub fn repo_root() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap().parent().unwrap().to_path_buf()
    }

    /// The project's Python, by the same lookup the app uses.
    pub fn python(root: &Path) -> PathBuf {
        crate::config::find_python(
            std::env::var("DASHBOARD_PYTHON").ok().as_deref(),
            root,
            &|p| p.is_file(),
            &crate::config::git_common_checkout,
        )
        .expect("a project Python for the tests")
    }
}
