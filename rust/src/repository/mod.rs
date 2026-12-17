//! Persistence and board storage repository layer.
//!
//! Hosts the SQLite board store, board operations, run journal, and report
//! storage, keeping service and transport code above the storage details.

pub mod board_ops;
pub mod db;
pub mod journal;
pub mod report_store;
pub mod runtime_settings;
