pub mod bridge;

use bridge::{
    frame_binary_response,
    open_external_url as open_auth_url,
    reveal_in_explorer as reveal_path,
    BridgeProcessManager,
    BridgeStatus,
};
use serde_json::Value;
use tauri::ipc::Response;
use tauri::{Manager, RunEvent, State};

#[derive(serde::Serialize)]
struct HostAppInfo {
    pid: u32,
    exe_path: String,
}

#[tauri::command]
fn get_host_app_info() -> HostAppInfo {
    let exe_path = std::env::current_exe()
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_default();
    HostAppInfo {
        pid: std::process::id(),
        exe_path,
    }
}

#[tauri::command]
fn quit_app(app: tauri::AppHandle, manager: State<'_, BridgeProcessManager>) {
    manager.stop();
    app.exit(0);
}

#[tauri::command]
fn get_bridge_status(manager: State<'_, BridgeProcessManager>) -> BridgeStatus {
    manager.status()
}

#[tauri::command]
fn bridge_request(
    manager: State<'_, BridgeProcessManager>,
    method: String,
    path: String,
    body: Option<Value>,
) -> Result<Value, String> {
    manager.request_json(&method, &path, body)
}

#[tauri::command]
fn bridge_read_file(
    manager: State<'_, BridgeProcessManager>,
    path: String,
) -> Result<Response, String> {
    let (bytes, content_type) = manager.read_file_bytes(&path)?;
    Ok(Response::new(frame_binary_response(&bytes, &content_type)))
}

#[tauri::command]
fn reveal_in_explorer(path: String) -> Result<(), String> {
    reveal_path(&path)
}

#[tauri::command]
fn open_external_url(url: String) -> Result<(), String> {
    open_auth_url(&url)
}

pub fn run() {
    let manager = BridgeProcessManager::new();
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .manage(manager)
        .setup(|app| {
            let resource_dir = app.path().resource_dir().ok();
            let state = app.state::<BridgeProcessManager>();
            if let Err(err) = state.start(resource_dir.as_deref()) {
                eprintln!("[SW Studio] Bridge start warning: {err}");
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            get_bridge_status,
            bridge_request,
            bridge_read_file,
            reveal_in_explorer,
            open_external_url,
            get_host_app_info,
            quit_app
        ])
        .build(tauri::generate_context!())
        .expect("error while building SW Studio Tauri application");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            let state = app_handle.state::<BridgeProcessManager>();
            state.stop();
        }
    });
}
