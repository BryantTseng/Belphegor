//! Library surface for `belphegord`, shared by the binary and the tests.

pub mod providers;
pub mod repository;
pub mod service;
pub mod transport;
pub mod utils;

// Root compatibility aliases for modules grouped into utils.
pub use utils::{bootstrap, catalog, config, process, sandbox, settings, version_format};

// Root compatibility aliases for modules grouped into transport/service.
pub use service::activity;
pub use service::agent_output;
pub use service::approvals_format;
pub use service::attachment;
pub use service::audit;
pub use service::boards;
pub use service::git_gates;
pub use service::intake;
pub use service::jobs;
pub use service::lifecycle;
pub use service::live_transcript;
pub use service::liveness;
pub use service::markdown;
pub use service::notifications;
pub use service::overview;
pub use service::pr_links;
pub use service::preview_support;
pub use service::prompt_build;
pub use service::prompts;
pub use service::purge;
pub use service::questions;
pub use service::report_summary;
pub use service::reports;
pub use service::routing;
pub use service::runner;
pub use service::runtime;
pub use service::session_rotation;
pub use service::settings_write;
pub use service::status;
pub use service::task_model;
pub use service::tools;
pub use service::transcript_stream;
pub use service::verification;
pub use service::workspace_ops;
pub use transport::api;
pub use transport::console;
pub use transport::mcp;
pub use transport::page_theme;
pub use transport::report_page;
pub use transport::report_routes;
pub use transport::routes;
pub use transport::signed_routes;
pub use transport::ui_backend;
pub use transport::webhook;

// Root compatibility aliases for modules grouped into repository.
pub use repository::{board_ops, db, journal, report_store};
