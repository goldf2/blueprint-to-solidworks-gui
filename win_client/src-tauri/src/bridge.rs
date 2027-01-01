use std::collections::VecDeque;
use std::env;
use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::Value;

const MAX_STDERR_BYTES: usize = 16 * 1024;
const MAX_JSON_ERROR_BYTES: usize = 256 * 1024;
const MAX_JSON_RESPONSE_BYTES: usize = 64 * 1024 * 1024;
const MAX_FILE_BYTES: u64 = 100 * 1024 * 1024;
const DEFAULT_HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(15);
const HTTP_CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const HTTP_WRITE_TIMEOUT: Duration = Duration::from_secs(15);
const HTTP_JSON_READ_TIMEOUT: Duration = Duration::from_secs(60);
const HTTP_FILE_READ_TIMEOUT: Duration = Duration::from_secs(120);

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ReadyHandshake {
    pub port: u16,
    pub token: String,
    pub pid: u32,
}

#[derive(Debug, Clone, Serialize)]
pub struct BridgeStatus {
    pub running: bool,
    pub mode: String,
    pub executable: String,
    pub repo_root: String,
    pub port: Option<u16>,
    pub pid: Option<u32>,
    pub error: String,
}

#[derive(Debug)]
struct RunningBridge {
    child: Child,
    stdin: Option<ChildStdin>,
    handshake: ReadyHandshake,
    mode: String,
    executable: String,
    repo_root: String,
    stderr_tail: Arc<Mutex<VecDeque<u8>>>,
}

pub struct BridgeProcessManager {
    state: Mutex<Option<RunningBridge>>,
    last_error: Mutex<String>,
    http_json_agent: ureq::Agent,
    http_file_agent: ureq::Agent,
}

impl Default for BridgeProcessManager {
    fn default() -> Self {
        Self::new()
    }
}

impl BridgeProcessManager {
    pub fn new() -> Self {
        let http_json_agent = ureq::AgentBuilder::new()
            .timeout_connect(HTTP_CONNECT_TIMEOUT)
            .timeout_write(HTTP_WRITE_TIMEOUT)
            .timeout_read(HTTP_JSON_READ_TIMEOUT)
            .build();
        let http_file_agent = ureq::AgentBuilder::new()
            .timeout_connect(HTTP_CONNECT_TIMEOUT)
            .timeout_write(HTTP_WRITE_TIMEOUT)
            .timeout_read(HTTP_FILE_READ_TIMEOUT)
            .build();
        Self {
            state: Mutex::new(None),
            last_error: Mutex::new(String::new()),
            http_json_agent,
            http_file_agent,
        }
    }

    pub fn status(&self) -> BridgeStatus {
        let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(ref mut running) = *guard {
            if let Ok(Some(exit_status)) = running.child.try_wait() {
                let tail = read_stderr_tail(&running.stderr_tail);
                let msg = if tail.is_empty() {
                    format!("桥接进程已退出 ({exit_status})")
                } else {
                    format!("桥接进程已退出 ({exit_status}): {tail}")
                };
                *guard = None;
                let mut err = self.last_error.lock().unwrap_or_else(|e| e.into_inner());
                *err = msg.clone();
                return BridgeStatus {
                    running: false,
                    mode: String::new(),
                    executable: String::new(),
                    repo_root: String::new(),
                    port: None,
                    pid: None,
                    error: msg,
                };
            }
            return BridgeStatus {
                running: true,
                mode: running.mode.clone(),
                executable: running.executable.clone(),
                repo_root: running.repo_root.clone(),
                port: Some(running.handshake.port),
                pid: Some(running.handshake.pid),
                error: String::new(),
            };
        }
        let err = self
            .last_error
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        BridgeStatus {
            running: false,
            mode: String::new(),
            executable: String::new(),
            repo_root: String::new(),
            port: None,
            pid: None,
            error: err,
        }
    }

    pub fn start(&self, resource_dir: Option<&Path>) -> Result<ReadyHandshake, String> {
        self.stop();

        let launch_plan = resolve_launch_plan(resource_dir).inspect_err(|msg| {
            let mut err = self.last_error.lock().unwrap_or_else(|e| e.into_inner());
            *err = msg.clone();
        })?;

        let mut cmd = Command::new(&launch_plan.executable);
        for arg in &launch_plan.args {
            cmd.arg(arg);
        }
        cmd.current_dir(&launch_plan.working_dir)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

        for (k, v) in &launch_plan.env_overrides {
            cmd.env(k, v);
        }

        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }

        let mut child = cmd.spawn().map_err(|e| {
            let msg = format!("启动桥接进程失败 ({}): {e}", launch_plan.executable.display());
            let mut err = self.last_error.lock().unwrap_or_else(|ex| ex.into_inner());
            *err = msg.clone();
            msg
        })?;

        let mut stdin = child.stdin.take();
        let stdout = child.stdout.take();
        let stderr = child.stderr.take();

        let stderr_tail = Arc::new(Mutex::new(VecDeque::with_capacity(MAX_STDERR_BYTES)));
        if let Some(stderr_pipe) = stderr {
            let tail_ref = Arc::clone(&stderr_tail);
            thread::Builder::new()
                .name("bp2sw-stderr-drain".to_string())
                .spawn(move || {
                    let mut reader = BufReader::new(stderr_pipe);
                    let mut buf = [0u8; 4096];
                    while let Ok(n) = reader.read(&mut buf) {
                        if n == 0 {
                            break;
                        }
                        let mut guard = tail_ref.lock().unwrap_or_else(|e| e.into_inner());
                        for &b in &buf[..n] {
                            if guard.len() >= MAX_STDERR_BYTES {
                                guard.pop_front();
                            }
                            guard.push_back(b);
                        }
                    }
                })
                .ok();
        }

        let (tx, rx) = mpsc::sync_channel::<Result<ReadyHandshake, String>>(1);
        if let Some(stdout_pipe) = stdout {
            thread::Builder::new()
                .name("bp2sw-stdout-reader".to_string())
                .spawn(move || {
                    let reader = BufReader::new(stdout_pipe);
                    let mut sent = false;
                    for line_result in reader.lines() {
                        let Ok(line) = line_result else {
                            break;
                        };
                        if !sent {
                            let trimmed = line.trim();
                            if trimmed.starts_with("READY ") {
                                let parsed = parse_ready_line(trimmed);
                                let _ = tx.send(parsed);
                                sent = true;
                            }
                        }
                    }
                    if !sent {
                        let _ = tx.send(Err("桥接进程在输出 READY 握手前已关闭输出流".to_string()));
                    }
                })
                .map_err(|e| {
                    terminate_child(child.id(), &mut child, stdin.take());
                    format!("创建 stdout 读取线程失败: {e}")
                })?;
        } else {
            terminate_child(child.id(), &mut child, stdin.take());
            return Err("无法捕获桥接进程 stdout".to_string());
        }

        let handshake = match rx.recv_timeout(DEFAULT_HANDSHAKE_TIMEOUT) {
            Ok(Ok(hs)) => hs,
            Ok(Err(msg)) => {
                let tail = read_stderr_tail(&stderr_tail);
                terminate_child(child.id(), &mut child, stdin.take());
                let full = if tail.is_empty() {
                    msg
                } else {
                    format!("{msg}\n{tail}")
                };
                let mut err = self.last_error.lock().unwrap_or_else(|e| e.into_inner());
                *err = full.clone();
                return Err(full);
            }
            Err(_) => {
                let tail = read_stderr_tail(&stderr_tail);
                terminate_child(child.id(), &mut child, stdin.take());
                let full = if tail.is_empty() {
                    "等待桥接服务 READY 握手超时".to_string()
                } else {
                    format!("等待桥接服务 READY 握手超时\n{tail}")
                };
                let mut err = self.last_error.lock().unwrap_or_else(|e| e.into_inner());
                *err = full.clone();
                return Err(full);
            }
        };

        {
            let mut err = self.last_error.lock().unwrap_or_else(|e| e.into_inner());
            err.clear();
        }
        let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
        *guard = Some(RunningBridge {
            child,
            stdin,
            handshake: handshake.clone(),
            mode: launch_plan.mode,
            executable: launch_plan.executable.display().to_string(),
            repo_root: launch_plan.repo_root_display,
            stderr_tail,
        });
        Ok(handshake)
    }

    pub fn stop(&self) {
        let taken = {
            let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
            guard.take()
        };
        if let Some(mut running) = taken {
            terminate_child(running.child.id(), &mut running.child, running.stdin.take());
        }
    }

    fn current_credentials(&self) -> Result<(u16, String), String> {
        let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let Some(ref mut running) = *guard else {
            return Err("本地桥接服务未启动".to_string());
        };
        if let Ok(Some(exit_status)) = running.child.try_wait() {
            let tail = read_stderr_tail(&running.stderr_tail);
            *guard = None;
            let msg = if tail.is_empty() {
                format!("本地桥接服务已退出 ({exit_status})")
            } else {
                format!("本地桥接服务已退出 ({exit_status}): {tail}")
            };
            let mut err = self.last_error.lock().unwrap_or_else(|e| e.into_inner());
            *err = msg.clone();
            return Err(msg);
        }
        Ok((running.handshake.port, running.handshake.token.clone()))
    }

    pub fn request_json(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
    ) -> Result<Value, String> {
        let normalized_method = validate_bridge_request(method, path)?;
        let (port, token) = self.current_credentials()?;
        let url = format!("http://127.0.0.1:{port}{path}");
        let auth_header = format!("Bearer {token}");

        let req = self
            .http_json_agent
            .request(normalized_method, &url)
            .set("Authorization", &auth_header)
            .set("Accept", "application/json");

        let resp_result = if normalized_method == "POST" {
            let payload = body.unwrap_or_else(|| Value::Object(serde_json::Map::new()));
            let payload_str = serde_json::to_string(&payload)
                .map_err(|e| format!("序列化请求体失败: {e}"))?;
            req.set("Content-Type", "application/json; charset=utf-8")
                .send_string(&payload_str)
        } else {
            req.call()
        };

        match resp_result {
            Ok(resp) => {
                let mut bytes = Vec::new();
                resp.into_reader()
                    .take((MAX_JSON_RESPONSE_BYTES + 1) as u64)
                    .read_to_end(&mut bytes)
                    .map_err(|e| sanitize_secret(&format!("读取桥接响应失败: {e}"), &token))?;
                if bytes.len() > MAX_JSON_RESPONSE_BYTES {
                    return Err("桥接响应超出大小上限".to_string());
                }
                if bytes.is_empty() {
                    return Ok(Value::Object(serde_json::Map::new()));
                }
                serde_json::from_slice::<Value>(&bytes)
                    .map_err(|e| sanitize_secret(&format!("解析桥接 JSON 响应失败: {e}"), &token))
            }
            Err(ureq::Error::Status(status, resp)) => {
                let mut err_bytes = Vec::new();
                let _ = resp
                    .into_reader()
                    .take(MAX_JSON_ERROR_BYTES as u64)
                    .read_to_end(&mut err_bytes);
                let msg = extract_http_error_message(&err_bytes, status);
                Err(sanitize_secret(&format!("HTTP {status}: {msg}"), &token))
            }
            Err(ureq::Error::Transport(transport)) => {
                Err(sanitize_secret(&format!("桥接通信失败: {transport}"), &token))
            }
        }
    }

    pub fn read_file_bytes(&self, file_path: &str) -> Result<(Vec<u8>, String), String> {
        validate_local_file_path(file_path)?;
        let (port, token) = self.current_credentials()?;
        let encoded = percent_encode_query_value(file_path);
        let url = format!("http://127.0.0.1:{port}/local/file?path={encoded}");
        let auth_header = format!("Bearer {token}");

        let resp = self
            .http_file_agent
            .get(&url)
            .set("Authorization", &auth_header)
            .call();

        match resp {
            Ok(ok_resp) => {
                let content_type = sanitize_content_type(
                    ok_resp
                        .header("Content-Type")
                        .unwrap_or("application/octet-stream"),
                );
                let mut bytes = Vec::new();
                ok_resp
                    .into_reader()
                    .take(MAX_FILE_BYTES + 1)
                    .read_to_end(&mut bytes)
                    .map_err(|e| sanitize_secret(&format!("读取本地文件响应失败: {e}"), &token))?;
                if (bytes.len() as u64) > MAX_FILE_BYTES {
                    return Err("文件超出 100 MiB 安全预览上限".to_string());
                }
                Ok((bytes, content_type))
            }
            Err(ureq::Error::Status(status, err_resp)) => {
                let mut err_bytes = Vec::new();
                let _ = err_resp
                    .into_reader()
                    .take(MAX_JSON_ERROR_BYTES as u64)
                    .read_to_end(&mut err_bytes);
                let msg = extract_http_error_message(&err_bytes, status);
                Err(sanitize_secret(&format!("HTTP {status}: {msg}"), &token))
            }
            Err(ureq::Error::Transport(transport)) => {
                Err(sanitize_secret(&format!("读取文件通信失败: {transport}"), &token))
            }
        }
    }
}

impl Drop for BridgeProcessManager {
    fn drop(&mut self) {
        self.stop();
    }
}

#[derive(Debug)]
struct LaunchPlan {
    mode: String,
    executable: PathBuf,
    args: Vec<String>,
    working_dir: PathBuf,
    env_overrides: Vec<(String, String)>,
    repo_root_display: String,
}

fn resolve_launch_plan(resource_dir: Option<&Path>) -> Result<LaunchPlan, String> {
    let exe_dir = env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.to_path_buf()));

    if let Some(sidecar) = discover_bundled_sidecar(resource_dir, exe_dir.as_deref()) {
        let working_dir = sidecar
            .parent()
            .map(|p| p.to_path_buf())
            .unwrap_or_else(|| PathBuf::from("."));
        return Ok(LaunchPlan {
            mode: "sidecar".to_string(),
            executable: sidecar,
            args: vec!["--port".to_string(), "0".to_string(), "--exit-on-stdin-eof".to_string()],
            working_dir,
            env_overrides: vec![
                ("PYTHONUNBUFFERED".to_string(), "1".to_string()),
                ("PYTHONIOENCODING".to_string(), "utf-8".to_string()),
            ],
            repo_root_display: String::new(),
        });
    }

    let repo_root = discover_repo_root(
        env::var("BP2SW_REPO_ROOT").ok().as_deref(),
        env::current_dir().ok().as_deref(),
        exe_dir.as_deref(),
    )
    .ok_or_else(|| {
        "未找到内置桥接程序或包含 bp2sw/studio_bridge.py 的仓库根目录（可设置 BP2SW_REPO_ROOT）"
            .to_string()
    })?;

    let python = discover_python(
        &repo_root,
        env::var("BP2SW_PYTHON").ok().as_deref(),
        env::var_os("PATH").as_deref(),
    )
    .ok_or_else(|| {
        "未找到可用的 Python 解释器（可设置 BP2SW_PYTHON 或创建仓库 .venv）".to_string()
    })?;

    let existing_pp = env::var("PYTHONPATH").unwrap_or_default();
    let sep = if cfg!(windows) { ";" } else { ":" };
    let new_pp = if existing_pp.is_empty() {
        repo_root.display().to_string()
    } else {
        format!("{}{sep}{existing_pp}", repo_root.display())
    };

    Ok(LaunchPlan {
        mode: "python".to_string(),
        executable: python,
        args: vec![
            "-u".to_string(),
            "-m".to_string(),
            "bp2sw.studio_bridge".to_string(),
            "--port".to_string(),
            "0".to_string(),
            "--exit-on-stdin-eof".to_string(),
        ],
        working_dir: repo_root.clone(),
        env_overrides: vec![
            ("PYTHONUNBUFFERED".to_string(), "1".to_string()),
            ("PYTHONIOENCODING".to_string(), "utf-8".to_string()),
            ("PYTHONPATH".to_string(), new_pp),
        ],
        repo_root_display: repo_root.display().to_string(),
    })
}

pub fn discover_bundled_sidecar(
    resource_dir: Option<&Path>,
    exe_dir: Option<&Path>,
) -> Option<PathBuf> {
    let bin_name = if cfg!(windows) {
        "bp2sw-studio-bridge.exe"
    } else {
        "bp2sw-studio-bridge"
    };
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Some(res) = resource_dir {
        candidates.push(res.join("studio_bridge").join(bin_name));
        candidates.push(res.join("resources").join("studio_bridge").join(bin_name));
    }
    if let Some(dir) = exe_dir {
        candidates.push(dir.join("resources").join("studio_bridge").join(bin_name));
        candidates.push(dir.join("studio_bridge").join(bin_name));
        if let Some(parent) = dir.parent() {
            candidates.push(parent.join("Resources").join("studio_bridge").join(bin_name));
        }
    }
    candidates.into_iter().find(|p| is_executable_file(p))
}

pub fn is_repo_root(dir: &Path) -> bool {
    dir.join("bp2sw").join("studio_bridge.py").is_file()
}

pub fn discover_repo_root(
    env_repo_root: Option<&str>,
    cwd: Option<&Path>,
    exe_dir: Option<&Path>,
) -> Option<PathBuf> {
    if let Some(raw) = env_repo_root {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            let candidate = PathBuf::from(trimmed);
            if is_repo_root(&candidate) {
                return Some(candidate);
            }
        }
    }

    let mut seeds: Vec<&Path> = Vec::new();
    if let Some(c) = cwd {
        seeds.push(c);
    }
    if let Some(e) = exe_dir {
        seeds.push(e);
    }

    for seed in seeds {
        let mut current = seed.to_path_buf();
        for _ in 0..8 {
            if is_repo_root(&current) {
                return Some(current);
            }
            if !current.pop() {
                break;
            }
        }
    }
    None
}

fn discover_python(
    repo_root: &Path,
    env_python: Option<&str>,
    path_env: Option<&std::ffi::OsStr>,
) -> Option<PathBuf> {
    if let Some(raw) = env_python {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            let candidate = PathBuf::from(trimmed);
            if is_executable_file(&candidate) {
                return Some(candidate);
            }
        }
    }

    let venv_candidates = if cfg!(windows) {
        vec![
            repo_root.join(".venv").join("Scripts").join("python.exe"),
            repo_root.join(".venv").join("bin").join("python"),
        ]
    } else {
        vec![
            repo_root.join(".venv").join("bin").join("python"),
            repo_root.join(".venv").join("bin").join("python3"),
            PathBuf::from("/opt/homebrew/bin/python3.12"),
            PathBuf::from("/opt/homebrew/bin/python3"),
            PathBuf::from("/usr/local/bin/python3"),
            PathBuf::from("/usr/bin/python3"),
        ]
    };

    for candidate in venv_candidates {
        if is_executable_file(&candidate) {
            return Some(candidate);
        }
    }

    if let Some(raw_path) = path_env {
        let names: &[&str] = if cfg!(windows) {
            &["python3.12.exe", "python3.exe", "python.exe"]
        } else {
            &["python3.12", "python3", "python"]
        };
        for dir in env::split_paths(raw_path) {
            if cfg!(windows) {
                let lower = dir.to_string_lossy().to_ascii_lowercase();
                if lower.contains("\\microsoft\\windowsapps") {
                    continue;
                }
            }
            for name in names {
                let candidate = dir.join(name);
                if is_executable_file(&candidate) {
                    return Some(candidate);
                }
            }
        }
    }

    None
}

fn is_executable_file(path: &Path) -> bool {
    if !path.is_file() {
        return false;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::metadata(path)
            .map(|m| m.permissions().mode() & 0o111 != 0)
            .unwrap_or(false)
    }
    #[cfg(not(unix))]
    {
        true
    }
}

pub fn parse_ready_line(line: &str) -> Result<ReadyHandshake, String> {
    let trimmed = line.trim();
    let Some(json_part) = trimmed.strip_prefix("READY ") else {
        return Err("无效的 READY 握手行前缀".to_string());
    };
    let parsed: ReadyHandshake = serde_json::from_str(json_part.trim())
        .map_err(|_| "READY 握手 JSON 格式无效".to_string())?;
    if parsed.port == 0 || parsed.token.trim().is_empty() {
        return Err("READY 握手字段无效".to_string());
    }
    Ok(parsed)
}

pub fn validate_bridge_request(method: &str, path: &str) -> Result<&'static str, String> {
    let normalized = match method.trim().to_ascii_uppercase().as_str() {
        "GET" => "GET",
        "POST" => "POST",
        _ => return Err(format!("不支持的桥接 HTTP 方法: {method}")),
    };

    if !path.starts_with("/local/") || path.len() <= "/local/".len() {
        return Err("桥接请求路径必须以 /local/ 开头".to_string());
    }

    for ch in path.chars() {
        if ch.is_control() || ch.is_whitespace() {
            return Err("桥接请求路径包含非法控制字符或空白".to_string());
        }
        if matches!(ch, '#' | '@' | '\\') {
            return Err(format!("桥接请求路径包含非法字符: {ch}"));
        }
    }

    let path_only = path.split('?').next().unwrap_or(path);
    let lower_path = path_only.to_ascii_lowercase();
    if path_only.contains("..")
        || lower_path.contains("%2e%2e")
        || lower_path.contains("%5c")
    {
        return Err("桥接请求路径不允许包含父目录跳转".to_string());
    }

    Ok(normalized)
}

pub fn validate_local_file_path(file_path: &str) -> Result<(), String> {
    if file_path.is_empty() {
        return Err("文件路径不能为空".to_string());
    }
    if file_path.chars().any(|c| c.is_control()) {
        return Err("文件路径包含非法控制字符".to_string());
    }
    Ok(())
}

pub fn percent_encode_query_value(value: &str) -> String {
    let mut out = String::with_capacity(value.len() * 3);
    for byte in value.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'.' | b'_' | b'~') {
            out.push(byte as char);
        } else {
            out.push('%');
            out.push(hex_upper(byte >> 4));
            out.push(hex_upper(byte & 0x0f));
        }
    }
    out
}

fn hex_upper(nibble: u8) -> char {
    match nibble {
        0..=9 => (b'0' + nibble) as char,
        10..=15 => (b'A' + (nibble - 10)) as char,
        _ => '0',
    }
}

pub fn frame_binary_response(bytes: &[u8], content_type: &str) -> Vec<u8> {
    let ct_bytes = content_type.as_bytes();
    let ct_len = u32::try_from(ct_bytes.len()).unwrap_or(0);
    let mut framed = Vec::with_capacity(4 + ct_len as usize + bytes.len());
    framed.extend_from_slice(&ct_len.to_le_bytes());
    framed.extend_from_slice(&ct_bytes[..ct_len as usize]);
    framed.extend_from_slice(bytes);
    framed
}

fn sanitize_content_type(raw: &str) -> String {
    let cleaned: String = raw
        .chars()
        .filter(|c| !c.is_control())
        .collect();
    let trimmed = cleaned.trim();
    if trimmed.is_empty() {
        "application/octet-stream".to_string()
    } else {
        trimmed.to_string()
    }
}

fn extract_http_error_message(body: &[u8], status: u16) -> String {
    if let Ok(json) = serde_json::from_slice::<Value>(body) {
        for key in ["error", "detail", "message"] {
            if let Some(s) = json.get(key).and_then(Value::as_str) {
                let trimmed = s.trim();
                if !trimmed.is_empty() {
                    return trimmed.to_string();
                }
            }
        }
    }
    let text = String::from_utf8_lossy(body);
    let trimmed = text.trim();
    if trimmed.is_empty() {
        format!("请求失败 ({status})")
    } else {
        trimmed.chars().take(300).collect()
    }
}

fn sanitize_secret(message: &str, token: &str) -> String {
    if token.is_empty() {
        return message.to_string();
    }
    message.replace(token, "[REDACTED]")
}

fn read_stderr_tail(buffer: &Arc<Mutex<VecDeque<u8>>>) -> String {
    let guard = buffer.lock().unwrap_or_else(|e| e.into_inner());
    let bytes: Vec<u8> = guard.iter().copied().collect();
    String::from_utf8_lossy(&bytes).trim().to_string()
}

fn terminate_child(pid: u32, child: &mut Child, stdin: Option<ChildStdin>) {
    drop(stdin);
    let graceful_deadline = Instant::now() + Duration::from_millis(1500);
    while Instant::now() < graceful_deadline {
        match child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) => thread::sleep(Duration::from_millis(50)),
            Err(_) => break,
        }
    }
    let _ = child.kill();
    let _ = child.wait();
    let _ = pid;
}

pub fn validate_external_auth_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("登录地址不能为空".to_string());
    }
    for ch in trimmed.chars() {
        let code = ch as u32;
        if code < 0x20 || code == 0x7f || ch.is_control() || ch.is_whitespace() {
            return Err("登录地址包含非法控制字符或空白".to_string());
        }
        if matches!(ch, '"' | '\'' | '`' | '<' | '>') {
            return Err("登录地址包含非法字符".to_string());
        }
    }

    let Some(scheme_sep) = trimmed.find("://") else {
        return Err("登录地址必须以 https:// 或本机 http:// 开头".to_string());
    };
    let scheme = trimmed[..scheme_sep].to_ascii_lowercase();
    let rest = &trimmed[scheme_sep + 3..];
    if rest.is_empty() || rest.starts_with('/') || rest.starts_with('?') || rest.starts_with('#') {
        return Err("登录地址缺少有效主机名".to_string());
    }

    let authority_end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    let authority = &rest[..authority_end];
    if authority.is_empty() || authority.contains('@') {
        return Err("登录地址主机部分无效".to_string());
    }

    let (host, port_opt) = if let Some(after_open) = authority.strip_prefix('[') {
        let Some(close_idx) = after_open.find(']') else {
            return Err("登录地址 IPv6 主机格式无效".to_string());
        };
        let ipv6_host = &authority[..=close_idx + 1];
        let trailing = &after_open[close_idx + 1..];
        let port = if trailing.is_empty() {
            None
        } else if let Some(p) = trailing.strip_prefix(':') {
            Some(p)
        } else {
            return Err("登录地址端口格式无效".to_string());
        };
        (ipv6_host, port)
    } else if let Some((h, p)) = authority.split_once(':') {
        (h, Some(p))
    } else {
        (authority, None)
    };

    if host.is_empty() || host.starts_with('/') || host.starts_with('?') {
        return Err("登录地址缺少有效主机名".to_string());
    }

    if let Some(port_str) = port_opt {
        if port_str.is_empty() || !port_str.bytes().all(|b| b.is_ascii_digit()) {
            return Err("登录地址端口无效".to_string());
        }
        let parsed_port: u16 = port_str
            .parse()
            .map_err(|_| "登录地址端口超出范围".to_string())?;
        if parsed_port == 0 {
            return Err("登录地址端口无效".to_string());
        }
    }

    match scheme.as_str() {
        "https" => Ok(trimmed.to_string()),
        "http" => {
            let lower_host = host.to_ascii_lowercase();
            if lower_host == "127.0.0.1" || lower_host == "localhost" || lower_host == "[::1]" {
                Ok(trimmed.to_string())
            } else {
                Err("仅允许 https:// 或本机回环 http:// 登录地址".to_string())
            }
        }
        _ => Err("仅允许 https:// 或本机回环 http:// 登录地址".to_string()),
    }
}

pub fn open_external_url(url: &str) -> Result<(), String> {
    let clean = validate_external_auth_url(url)?;

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        Command::new("powershell.exe")
            .creation_flags(CREATE_NO_WINDOW)
            .env("SW_AUTH_URL", &clean)
            .args([
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                "Start-Process $env:SW_AUTH_URL",
            ])
            .spawn()
            .map_err(|e| format!("无法打开外部浏览器: {e}"))?;
        Ok(())
    }

    #[cfg(target_os = "macos")]
    {
        Command::new("open")
            .arg(&clean)
            .spawn()
            .map_err(|e| format!("无法打开外部浏览器: {e}"))?;
        Ok(())
    }

    #[cfg(all(unix, not(target_os = "macos")))]
    {
        Command::new("xdg-open")
            .arg(&clean)
            .spawn()
            .map_err(|e| format!("无法打开外部浏览器: {e}"))?;
        Ok(())
    }
}

pub fn reveal_in_explorer(raw_path: &str) -> Result<(), String> {
    if raw_path.is_empty() {
        return Err("路径不能为空".to_string());
    }
    if raw_path.chars().any(|c| c.is_control()) {
        return Err("路径包含非法控制字符".to_string());
    }
    let target = Path::new(raw_path);
    if !target.exists() {
        return Err(format!("文件或目录不存在: {raw_path}"));
    }

    #[cfg(target_os = "windows")]
    {
        let mut cmd = Command::new("explorer.exe");
        if target.is_dir() {
            cmd.arg(target);
        } else {
            cmd.arg(format!("/select,{}", target.display()));
        }
        cmd.spawn()
            .map_err(|e| format!("无法打开资源管理器: {e}"))?;
        Ok(())
    }

    #[cfg(target_os = "macos")]
    {
        Command::new("open")
            .arg("-R")
            .arg(target)
            .spawn()
            .map_err(|e| format!("无法在访达中显示: {e}"))?;
        Ok(())
    }

    #[cfg(all(unix, not(target_os = "macos")))]
    {
        let dir = if target.is_dir() {
            target
        } else {
            target.parent().unwrap_or(target)
        };
        Command::new("xdg-open")
            .arg(dir)
            .spawn()
            .map_err(|e| format!("无法打开文件管理器: {e}"))?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn make_temp_dir(label: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = env::temp_dir().join(format!("sw-studio-{label}-{nanos}"));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn test_parse_ready_line_valid_and_invalid() {
        let hs = parse_ready_line(r#"READY {"port": 51234, "token": "tok-123", "pid": 4242}"#)
            .expect("should parse valid READY line");
        assert_eq!(
            hs,
            ReadyHandshake {
                port: 51234,
                token: "tok-123".to_string(),
                pid: 4242
            }
        );

        assert!(parse_ready_line(r#"INFO {"port": 51234, "token": "t", "pid": 1}"#).is_err());
        assert!(parse_ready_line(r#"READY {"port": 0, "token": "t", "pid": 1}"#).is_err());
        assert!(parse_ready_line(r#"READY {"port": 8080, "token": "", "pid": 1}"#).is_err());
        assert!(parse_ready_line("READY not-json").is_err());

        let sentinel = "SUPER_SECRET_SENTINEL_TOKEN_12345";
        let err_prefix = parse_ready_line(&format!(r#"INFO {{"token": "{sentinel}"}}"#)).unwrap_err();
        assert!(!err_prefix.contains(sentinel));
        let err_json = parse_ready_line(&format!(r#"READY {{"token": "{sentinel}""#)).unwrap_err();
        assert!(!err_json.contains(sentinel));
        let err_field = parse_ready_line(&format!(r#"READY {{"port": 0, "token": "{sentinel}", "pid": 1}}"#)).unwrap_err();
        assert!(!err_field.contains(sentinel));
    }

    #[test]
    fn test_validate_bridge_request() {
        assert_eq!(
            validate_bridge_request("get", "/local/health").unwrap(),
            "GET"
        );
        assert_eq!(
            validate_bridge_request("POST", "/local/workspace/scan").unwrap(),
            "POST"
        );
        assert_eq!(
            validate_bridge_request("GET", "/local/jobs/abc?log_offset=4").unwrap(),
            "GET"
        );

        assert!(validate_bridge_request("DELETE", "/local/health").is_err());
        assert!(validate_bridge_request("GET", "/remote/health").is_err());
        assert!(validate_bridge_request("GET", "/local/").is_err());
        assert!(validate_bridge_request("GET", "/local/../secret").is_err());
        assert!(validate_bridge_request("GET", "/local/a%2e%2e/b").is_err());
        assert!(validate_bridge_request("GET", "/local/a b").is_err());
        assert!(validate_bridge_request("GET", "/local/a\nb").is_err());
        assert!(validate_bridge_request("GET", "/local/a#frag").is_err());
        assert!(validate_bridge_request("GET", "/local/a@host").is_err());
        assert!(validate_bridge_request("GET", "/local/a\\b").is_err());
    }

    #[test]
    fn test_percent_encode_query_value() {
        assert_eq!(
            percent_encode_query_value("C:\\图纸\\part-1_v2.0~a.pdf"),
            "C%3A%5C%E5%9B%BE%E7%BA%B8%5Cpart-1_v2.0~a.pdf"
        );
        assert_eq!(
            percent_encode_query_value("a b&c=d#e?f+g"),
            "a%20b%26c%3Dd%23e%3Ff%2Bg"
        );
    }

    #[test]
    fn test_is_repo_root_and_discovery() {
        let dir = make_temp_dir("repo");
        assert!(!is_repo_root(&dir));
        fs::create_dir_all(dir.join("bp2sw")).unwrap();
        fs::write(dir.join("bp2sw").join("__init__.py"), b"").unwrap();
        assert!(!is_repo_root(&dir));
        fs::write(dir.join("bp2sw").join("studio_bridge.py"), b"").unwrap();
        assert!(is_repo_root(&dir));

        let found = discover_repo_root(Some(dir.to_str().unwrap()), None, None);
        assert_eq!(found.as_deref(), Some(dir.as_path()));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_non_running_bridge_returns_error() {
        let manager = BridgeProcessManager::new();
        assert!(!manager.status().running);
        assert!(manager.request_json("GET", "/local/health", None).is_err());
        assert!(manager.read_file_bytes("/tmp/test.stl").is_err());
    }

    #[test]
    fn test_frame_binary_response_layout() {
        let framed = frame_binary_response(&[1, 2, 3, 4], "model/stl");
        let len = u32::from_le_bytes([framed[0], framed[1], framed[2], framed[3]]) as usize;
        assert_eq!(len, "model/stl".len());
        assert_eq!(&framed[4..4 + len], b"model/stl");
        assert_eq!(&framed[4 + len..], &[1, 2, 3, 4]);
    }

    #[test]
    fn test_sanitize_secret_redacts_token() {
        let out = sanitize_secret("failed with Bearer tok-secret-999", "tok-secret-999");
        assert!(!out.contains("tok-secret-999"));
        assert!(out.contains("[REDACTED]"));
    }

    #[test]
    fn test_reveal_in_explorer_validation() {
        assert!(reveal_in_explorer("").is_err());
        assert!(reveal_in_explorer("C:\\bad\0path").is_err());
        assert!(reveal_in_explorer("/definitely/nonexistent/bp2sw/file.pdf").is_err());
    }

    #[test]
    fn test_validate_external_auth_url_valid() {
        assert_eq!(
            validate_external_auth_url(
                "https://casdoor.xiangshu.me/login/oauth/authorize?client_id=abc&state=xyz"
            )
            .unwrap(),
            "https://casdoor.xiangshu.me/login/oauth/authorize?client_id=abc&state=xyz"
        );
        assert_eq!(
            validate_external_auth_url("  https://sw.oaktechz.com/auth/start  ").unwrap(),
            "https://sw.oaktechz.com/auth/start"
        );
        assert_eq!(
            validate_external_auth_url("http://localhost:8788/callback?code=1").unwrap(),
            "http://localhost:8788/callback?code=1"
        );
        assert_eq!(
            validate_external_auth_url("http://127.0.0.1:8788/cb").unwrap(),
            "http://127.0.0.1:8788/cb"
        );
        assert_eq!(
            validate_external_auth_url("http://[::1]:8788/cb").unwrap(),
            "http://[::1]:8788/cb"
        );
        assert_eq!(
            validate_external_auth_url("http://localhost/cb").unwrap(),
            "http://localhost/cb"
        );
    }

    #[test]
    fn test_validate_external_auth_url_rejects_unsafe() {
        let bad_urls = [
            "",
            "   ",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "http://example.com/login",
            "http://192.168.1.20:8788/login",
            "http://localhost.evil.com/login",
            "http://127.0.0.1.evil.com/login",
            "https:///no-host",
            "https://?query=1",
            "https://",
            "https://user@casdoor.xiangshu.me/login",
            "https://casdoor.xiangshu.me:99999/login",
            "https://casdoor.xiangshu.me:0/login",
            "https://casdoor.xiangshu.me/a b",
            "https://casdoor.xiangshu.me/a\"b",
            "https://casdoor.xiangshu.me/a'b",
            "https://casdoor.xiangshu.me/a`b",
            "https://casdoor.xiangshu.me/a<b>c",
            "https://casdoor.xiangshu.me/a\nb",
            "https://casdoor.xiangshu.me/a\x7fb",
            "https://casdoor.xiangshu.me/a\0b",
            "ftp://casdoor.xiangshu.me/file",
        ];
        for url in bad_urls {
            assert!(
                validate_external_auth_url(url).is_err(),
                "expected reject for url: {url:?}"
            );
        }
    }
}
