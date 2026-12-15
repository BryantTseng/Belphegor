//! `belphegord` — Rust board API server.
//!
//! Serves the ported `/api/*`, `/kanban` console, signed-link/report routes and
//! webhook catch-all from the existing SQLite board file. Python remains the
//! default backend (not wired to this binary); `--init-config` bootstraps a
//! config without Python.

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
    let env: std::collections::HashMap<String, String> = std::env::vars().collect();
    let settings = Settings::load(&env);

    // Shared live-run bookkeeping: the runner owns the same map `/api/status`
    // reads (`runtime.active_jobs()`), so both stay in sync.
    let active_jobs = Arc::new(std::sync::Mutex::new(std::collections::HashMap::new()));
    let runner = belphegord::runner::Runner::new(cfg.clone(), env.clone(), active_jobs.clone());
    runner.finish_orphan_runs();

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
        .with_graceful_shutdown(shutdown_signal())
        .await?;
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

async fn shutdown_signal() {
    let ctrl_c = async {
        if let Err(err) = tokio::signal::ctrl_c().await {
            tracing::warn!(%err, "failed to listen for ctrl-c");
        }
    };

    #[cfg(unix)]
    let terminate = async {
        match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            Ok(mut signal) => {
                signal.recv().await;
            }
            Err(err) => tracing::warn!(%err, "failed to listen for SIGTERM"),
        }
    };

    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }
    belphegord::status::set_shutting_down(true);
    tracing::info!("shutting down");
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
