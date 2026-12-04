#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::ffi::OsString;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::Duration;

use tauri::{
    AppHandle, Manager, RunEvent, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent,
};
use tauri_plugin_opener::OpenerExt;
use tauri_plugin_shell::process::{CommandChild, CommandEvent};
use tauri_plugin_shell::ShellExt;
use tokio::sync::{mpsc, Notify};
use tokio::time::timeout;

const STARTUP_LIMIT: Duration = Duration::from_secs(60);
const STOP_LIMIT: Duration = Duration::from_secs(8);

#[derive(Default)]
struct Backend {
    child: Mutex<Option<CommandChild>>,
    port: Mutex<Option<u16>>,
    stopping: AtomicBool,
    can_exit: AtomicBool,
    ended: Notify,
}

fn ready_url(line: &[u8]) -> Option<Url> {
    let record = std::str::from_utf8(line)
        .ok()?
        .trim_end_matches(['\r', '\n']);
    let url = Url::parse(record.strip_prefix("SKYWATCH_READY ")?).ok()?;
    let token = url.fragment()?.strip_prefix("session=")?;
    if url.scheme() != "http"
        || url.host_str() != Some("127.0.0.1")
        || url.port()? == 0
        || url.path() != "/"
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || !(16..=128).contains(&token.len())
        || !token
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))
    {
        return None;
    }
    Some(url)
}

fn local_app_url() -> &'static str {
    if cfg!(target_os = "windows") {
        "http://tauri.localhost"
    } else {
        "tauri://localhost"
    }
}

fn allowed_navigation(url: &Url, port: Option<u16>) -> bool {
    if !url.username().is_empty() || url.password().is_some() {
        return false;
    }
    let app = Url::parse(local_app_url()).expect("fixed Tauri URL");
    let shell =
        url.scheme() == app.scheme() && url.host_str() == app.host_str() && url.port().is_none();
    let dashboard = port.is_some()
        && url.scheme() == "http"
        && url.host_str() == Some("127.0.0.1")
        && url.port() == port;
    shell || dashboard
}

fn open_external(app: &AppHandle, url: &Url) {
    if url.scheme() == "https"
        && url.host_str().is_some()
        && url.username().is_empty()
        && url.password().is_none()
    {
        let _ = app.opener().open_url(url.as_str(), None::<&str>);
    }
}

fn backend_args(app: &AppHandle) -> Result<Vec<OsString>, tauri::Error> {
    let root = app.path().app_data_dir()?;
    let mut profiles = root.join("profiles").into_os_string();
    let mut data = root.join("data").into_os_string();
    let mut site = None;
    let mut args = std::env::args_os().skip(1);
    while let Some(flag) = args.next() {
        match flag.to_str() {
            Some("--profiles-dir") => {
                if let Some(value) = args.next() {
                    profiles = value;
                }
            }
            Some("--data-dir") => {
                if let Some(value) = args.next() {
                    data = value;
                }
            }
            Some("--site") => site = args.next(),
            _ => {}
        }
    }
    let mut command = vec!["--profiles-dir".into(), profiles, "--data-dir".into(), data];
    if let Some(path) = site {
        command.extend(["--site".into(), path]);
    }
    Ok(command)
}

fn error_page(window: &WebviewWindow, code: &str) {
    let url = Url::parse(&format!("{}/index.html?problem={code}", local_app_url()))
        .expect("fixed Sky Watch error URL");
    let _ = window.navigate(url);
}

fn finish(state: &Backend, kill: bool) {
    if let Some(child) = state.child.lock().expect("backend lock").take() {
        if kill {
            let _ = child.kill();
        }
    }
    state.ended.notify_one();
}

async fn watch_backend(window: WebviewWindow, mut events: mpsc::Receiver<CommandEvent>) {
    let state = window.state::<Backend>();
    let ready = timeout(STARTUP_LIMIT, async {
        while let Some(event) = events.recv().await {
            match event {
                CommandEvent::Stdout(line) if line.starts_with(b"SKYWATCH_READY") => {
                    return ready_url(&line).ok_or("handshake");
                }
                CommandEvent::Terminated(_) => return Err("engine-exited"),
                _ => {}
            }
        }
        Err("engine-exited")
    })
    .await;

    match ready {
        Ok(Ok(url)) => {
            *state.port.lock().expect("navigation lock") = url.port();
            if !state.stopping.load(Ordering::SeqCst) && window.navigate(url).is_err() {
                finish(&state, true);
                error_page(&window, "dashboard");
                return;
            }
        }
        Ok(Err(code)) => {
            finish(&state, code == "handshake");
            if !state.stopping.load(Ordering::SeqCst) {
                error_page(&window, code);
            }
            return;
        }
        Err(_) => {
            finish(&state, true);
            if !state.stopping.load(Ordering::SeqCst) {
                error_page(&window, "timeout");
            }
            return;
        }
    }

    while let Some(event) = events.recv().await {
        if matches!(event, CommandEvent::Terminated(_)) {
            break;
        }
    }
    finish(&state, false);
    if !state.stopping.load(Ordering::SeqCst) {
        error_page(&window, "engine-exited");
    }
}

fn request_stop(app: &AppHandle) {
    let state = app.state::<Backend>();
    if state.stopping.swap(true, Ordering::SeqCst) {
        return;
    }
    let waiting = {
        let mut slot = state.child.lock().expect("backend lock");
        slot.as_mut()
            .is_some_and(|child| child.write(b"stop\n").is_ok())
    };
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let state = app.state::<Backend>();
        if !waiting || timeout(STOP_LIMIT, state.ended.notified()).await.is_err() {
            finish(&state, true);
        }
        state.can_exit.store(true, Ordering::SeqCst);
        app.exit(0);
    });
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .plugin(
            tauri_plugin_opener::Builder::new()
                .open_js_links_on_click(false)
                .build(),
        )
        .manage(Backend::default())
        .setup(|app| {
            let navigation = app.handle().clone();
            let external = app.handle().clone();
            let window =
                WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                    .title("Sky Watch")
                    .inner_size(1180.0, 820.0)
                    .min_inner_size(720.0, 540.0)
                    .on_navigation(move |url| {
                        let state = navigation.state::<Backend>();
                        let port = *state.port.lock().expect("navigation lock");
                        let allowed = allowed_navigation(url, port);
                        if !allowed {
                            open_external(&navigation, url);
                        }
                        allowed
                    })
                    .on_new_window(move |url, _features| {
                        open_external(&external, &url);
                        tauri::webview::NewWindowResponse::Deny
                    })
                    .build()?;
            let close = app.handle().clone();
            window.on_window_event(move |event| {
                if let WindowEvent::CloseRequested { api, .. } = event {
                    api.prevent_close();
                    request_stop(&close);
                }
            });

            let Ok(args) = backend_args(app.handle()) else {
                error_page(&window, "profile-dir");
                return Ok(());
            };
            let launched = app.shell().sidecar("skywatch-backend").and_then(|command| {
                command
                    .args(args)
                    .set_process_group(true)
                    .kill_on_drop(true)
                    .spawn()
            });
            match launched {
                Ok((events, child)) => {
                    *app.state::<Backend>().child.lock().expect("backend lock") = Some(child);
                    tauri::async_runtime::spawn(watch_backend(window, events));
                }
                Err(_) => error_page(&window, "missing-engine"),
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("could not initialize Sky Watch")
        .run(|app, event| {
            if let RunEvent::ExitRequested { api, .. } = event {
                if !app.state::<Backend>().can_exit.load(Ordering::SeqCst) {
                    api.prevent_exit();
                    request_stop(app);
                }
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ready_requires_exact_loopback_and_session() {
        let valid = b"SKYWATCH_READY http://127.0.0.1:49322/#session=abcDEF_123456789-\n";
        assert_eq!(ready_url(valid).and_then(|url| url.port()), Some(49322));
        for invalid in [
            "http://localhost:49322/#session=abcDEF_123456789-",
            "http://127.0.0.1:49322.evil.example/#session=abcDEF_123456789-",
            "http://127.0.0.1:49322/?session=abcDEF_123456789-",
            "https://127.0.0.1:49322/#session=abcDEF_123456789-",
            "http://user@127.0.0.1:49322/#session=abcDEF_123456789-",
            "http://127.0.0.1:49322/#session=abcDEF_123456789-&extra=1",
        ] {
            assert!(ready_url(format!("SKYWATCH_READY {invalid}").as_bytes()).is_none());
        }
    }

    #[test]
    fn navigation_is_limited_to_one_dashboard_origin() {
        let url = |value| Url::parse(value).unwrap();
        assert!(allowed_navigation(
            &url("http://127.0.0.1:49322/api/v1"),
            Some(49322)
        ));
        assert!(!allowed_navigation(&url("http://127.0.0.1:49322/"), None));
        assert!(!allowed_navigation(
            &url("http://127.0.0.1:49323/"),
            Some(49322)
        ));
        assert!(!allowed_navigation(
            &url("https://example.com/"),
            Some(49322)
        ));
    }
}
