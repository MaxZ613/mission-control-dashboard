fn main() {
    // An app manifest makes every custom command opt-in: the capability must list `allow-<command>` (plan §7, brief S §1).
    tauri_build::try_build(
        tauri_build::Attributes::new().app_manifest(
            tauri_build::AppManifest::new().commands(&["get_api_base", "backend_status", "restart_backend", "sign_request", "verify_response", "open_desktop_session", "toast_identity", "presence_status", "presence_enroll", "presence_sign"]),
        ),
    )
    .expect("failed to run tauri-build");
}
