//! Orchestration and business-logic services.

pub mod activity;
pub mod agent_output;
pub mod audit;
pub mod git_gates;
pub mod intake;
pub mod jobs;
pub mod lifecycle;
pub mod live_transcript;
pub mod liveness;
pub mod notifications;
pub mod overview;
pub mod pr_links;
pub mod prompt_build;
pub mod prompts;
pub mod purge;
pub mod questions;
pub mod report_summary;
pub mod reports;
pub mod routing;
pub mod runner;
pub mod runtime;
pub mod session_rotation;
pub mod settings_write;
pub mod transcript_stream;
pub mod verification;
pub mod workspace_ops;
