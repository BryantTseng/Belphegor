//! Agent providers (`claude` / `opencode` / `agy`) and shared provider plumbing,
//! mirroring `providers/__init__.py`.

pub mod agent;
pub use agent::{agy, claude, common, opencode};

pub use crate::process::cwd_env;
pub use common::{
    AgentError, AgentResult, RunHooks, RunTaskRequest, describe_step, describe_tool,
    parse_json_line, subagent_label,
};
