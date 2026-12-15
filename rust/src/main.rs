//! `belphegord` — Rust board API server.
//!
//! Serves the ported `/api/*`, `/kanban` console, signed-link/report routes and
//! webhook catch-all from the existing SQLite board file. `--init-config`
//! bootstraps a config without Python.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use sha2::{Digest, Sha256};

use belphegord::api::{self, AppState};
use belphegord::config::{self, Config};
use belphegord::settings::Settings;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .with_max_level(tracing::Level::INFO)
        .init();

    let mut cfg = Config::from_process();
    apply_cli_overrides(&mut cfg)?;

    // One read of env + config.toml at startup: the settings routes keep this
    // snapshot (POST /api/settings refreshes it after a write).
    let mut env: std::collections::HashMap<String, String> = std::env::vars().collect();
    config::merge_secret_env(&mut env, &cfg.config_file);
    let settings = Settings::load(&env);

    // Shared live-run bookkeeping: the runner owns the same map `/api/status`
    // reads (`runtime.active_jobs()`), so both stay in sync.
    let active_jobs = Arc::new(std::sync::Mutex::new(std::collections::HashMap::new()));
    let runner = belphegord::runner::Runner::new(cfg.clone(), env.clone(), active_jobs.clone());
    runner.finish_orphan_runs();
    let runtime = Arc::clone(runner.runtime());
    let reconcile_runtime = Arc::clone(&runtime);
    std::thread::spawn(move || belphegord::lifecycle::reconcile_loop(&reconcile_runtime));

    let state = AppState {
        config: Arc::new(cfg.clone()),
        settings: Arc::new(std::sync::RwLock::new(settings)),
        env: Arc::new(std::sync::Mutex::new(env)),
        active_jobs,
        runner,
        version: Arc::from(config::version()),
        build_id: Arc::from(build_id()),
        static_dir: belphegord::routes::static_dir(),
        catalog: Arc::new(belphegord::catalog::CatalogState::new()),
    };

    let address = format!("{}:{}", cfg.bind, cfg.port);
    let listener = tokio::net::TcpListener::bind(&address).await?;
    tracing::info!(
        %address,
        db = %cfg.db_path.display(),
        "belphegord board API"
    );

    axum::serve(listener, api::router(state))
        .with_graceful_shutdown(shutdown_signal(Arc::clone(&runtime)))
        .await?;
    if runtime.force() {
        belphegord::lifecycle::force_stop(&runtime);
    }
    let code = runtime.exit_code();
    if code != 0 {
        std::process::exit(code);
    }
    Ok(())
}

/// `--bind <addr>` / `--port <n>` override the resolved config.
fn apply_cli_overrides(cfg: &mut Config) -> Result<(), Box<dyn std::error::Error>> {
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--bind" => {
                cfg.bind = args
                    .next()
                    .ok_or("--bind needs an address (for example 127.0.0.1)")?;
            }
            "--port" => {
                let raw = args.next().ok_or("--port needs a number")?;
                cfg.port = raw.parse().map_err(|_| format!("invalid --port: {raw}"))?;
            }
            "--init-config" => match belphegord::bootstrap::init() {
                Ok(_) => std::process::exit(0),
                Err(err) => {
                    eprintln!("{err}");
                    std::process::exit(1);
                }
            },
            "--help" | "-h" => {
                println!("usage: belphegord [--bind ADDR] [--port PORT] [--init-config]");
                std::process::exit(0);
            }
            other => return Err(format!("unknown argument: {other}").into()),
        }
    }
    Ok(())
}

async fn shutdown_signal(rt: Arc<belphegord::runtime::Runtime>) {
    let mut shutdown_started = false;

    #[cfg(unix)]
    let mut interrupt = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt())
        .map_err(|err| tracing::warn!(%err, "failed to listen for SIGINT"))
        .ok();
    #[cfg(unix)]
    let mut terminate = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        .map_err(|err| tracing::warn!(%err, "failed to listen for SIGTERM"))
        .ok();

    loop {
        if !shutdown_started && rt.is_shutdown() {
            shutdown_started = true;
            belphegord::status::set_shutting_down(true);
            log_shutdown(&rt);
        }
        if shutdown_started && (rt.force() || rt.active_kinds().is_empty()) {
            break;
        }

        #[cfg(unix)]
        let signal = tokio::select! {
            _ = wait_signal(&mut interrupt) => Some("interrupt"),
            _ = wait_signal(&mut terminate) => Some("terminate"),
            _ = tokio::time::sleep(std::time::Duration::from_millis(100)) => None,
        };
        #[cfg(not(unix))]
        let signal = tokio::select! {
            _ = tokio::signal::ctrl_c() => Some("interrupt"),
            _ = tokio::time::sleep(std::time::Duration::from_millis(100)) => None,
        };

        if let Some(name) = signal {
            if !shutdown_started {
                shutdown_started = true;
                rt.shutdown();
                belphegord::status::set_shutting_down(true);
                tracing::info!(signal = name, "shutting down");
                log_shutdown(&rt);
            } else {
                tracing::warn!(signal = name, "second signal: stopping active runs now");
                rt.set_force(true);
            }
        }
    }
}

#[cfg(unix)]
async fn wait_signal(signal: &mut Option<tokio::signal::unix::Signal>) {
    match signal {
        Some(signal) => {
            let _ = signal.recv().await;
        }
        None => std::future::pending::<()>().await,
    }
}

fn log_shutdown(rt: &belphegord::runtime::Runtime) {
    let active = rt.active_kinds();
    if active.is_empty() {
        tracing::info!(reason = %rt.shutdown_reason(), "shutting down");
    } else {
        tracing::info!(
            reason = %rt.shutdown_reason(),
            jobs = %belphegord::lifecycle::describe_jobs(&active),
            "shutting down after active runs finish; signal again to stop them now"
        );
    }
}

/// Identity of the committed board bundle, mirroring `belphegor/build_info.py`:
/// first 12 hex of sha256 over `app.js` then `assets/app.css`, each preceded by
/// its filename and a NUL and followed by a NUL. Returns `""` when the build
/// tree is not available, which is what Python returns when nothing was hashed.
fn build_id() -> String {
    let root = repo_root();
    let inputs = [
        root.join("console/static/kanban/app.js"),
        root.join("console/static/kanban/assets/app.css"),
    ];
    let mut digest = Sha256::new();
    for path in &inputs {
        let Some(name) = path.file_name() else {
            return String::new();
        };
        let Ok(bytes) = std::fs::read(path) else {
            return String::new();
        };
        digest.update(name.as_encoded_bytes());
        digest.update([0u8]);
        digest.update(&bytes);
        digest.update([0u8]);
    }
    let hex = format!("{:x}", digest.finalize());
    hex.chars().take(12).collect()
}

/// Repo root of the build tree (`rust/` lives at its top level).
fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .to_path_buf()
}
