//! Agent providers (`claude` / `opencode` / `agy`) and shared provider plumbing,
//! mirroring `providers/__init__.py`.

pub mod agy;
pub mod claude;
pub mod common;
pub mod opencode;
pub mod opencode_live;

pub use crate::process::cwd_env;
pub use common::{
    AgentError, AgentResult, RunHooks, RunTaskRequest, describe_step, describe_tool,
    parse_json_line, subagent_label,
};
