//! `GET /api/boards` (`belphegor/overview.py::boards_overview`): boards mapped
//! to workdirs/tasks root, unlinked repos, and standard-column status.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

use serde::Serialize;

use crate::boards::STANDARD_COLUMNS;
use crate::config::Config;
use crate::preview_support::discover_workdirs;
use crate::repository::db::{self, DbError};

#[derive(Debug, Clone, Serialize)]
pub struct BoardsOverview {
    pub boards: Vec<BoardRow>,
    pub unlinked_repos: Vec<UnlinkedRepo>,
    pub repos_root: String,
    pub tasks_root: String,
    pub standard_columns: Vec<String>,
    pub error: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct BoardRow {
    pub id: String,
    pub name: String,
    pub url: String,
    pub mode: String,
    pub repo_name: Option<String>,
    pub repos: Vec<String>,
    pub target_path: String,
    pub columns: Vec<String>,
    pub missing_columns: Vec<String>,
    pub card_count: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct UnlinkedRepo {
    pub name: String,
    pub path: String,
    pub repos: Vec<String>,
}

fn path_text(path: &Path) -> String {
    let text = path.to_string_lossy();
    if text.len() > 1 {
        text.trim_end_matches('/').to_string()
    } else {
        text.into_owned()
    }
}

fn parent_text(path: &Path) -> String {
    match path.parent() {
        Some(parent) if !parent.as_os_str().is_empty() => path_text(parent),
        Some(_) => ".".to_string(),
        None => path_text(path),
    }
}

fn error_text(err: DbError) -> String {
    match err {
        DbError::Value(message) | DbError::Key(message) => message,
        DbError::Db(err) => err.to_string(),
        DbError::Io(err) => err.to_string(),
    }
}

fn list_boards(config: &Config) -> Result<Vec<crate::api::BoardSummary>, String> {
    let conn = db::open(&config.db_path).map_err(|err| err.to_string())?;
    db::boards(&conn, &config.public_url).map_err(error_text)
}

fn missing_columns(columns: &[String]) -> Vec<String> {
    let present: HashSet<String> = columns.iter().map(|column| column.to_lowercase()).collect();
    STANDARD_COLUMNS
        .iter()
        .filter(|standard| !present.contains(&standard.to_lowercase()))
        .map(|standard| (*standard).to_string())
        .collect()
}

pub fn boards_overview(config: &Config) -> BoardsOverview {
    let workdirs: HashMap<String, Vec<(String, PathBuf)>> =
        discover_workdirs(config).unwrap_or_default();
    let mut board_rows = Vec::new();
    let mut board_keys: HashSet<String> = HashSet::new();
    let mut error = None;

    let raw_boards = match list_boards(config) {
        Ok(rows) => rows,
        Err(message) => {
            error = Some(message);
            Vec::new()
        }
    };

    for board in raw_boards {
        let bname = board.name;
        let bkey = db::py_strip(&bname).to_lowercase();
        if !bkey.is_empty() {
            board_keys.insert(bkey.clone());
        }
        let subs = workdirs.get(&bkey).cloned().unwrap_or_default();
        let target_path = match subs.len() {
            1 => path_text(&subs[0].1),
            n if n > 1 => parent_text(&subs[0].1),
            _ => path_text(&config.tasks_root),
        };
        let columns = board.columns;
        let missing = missing_columns(&columns);
        let repos: Vec<String> = subs.iter().map(|(name, _)| name.clone()).collect();
        board_rows.push(BoardRow {
            id: board.id,
            name: bname,
            url: board.url,
            mode: if subs.is_empty() {
                "scratch".to_string()
            } else {
                "worktree".to_string()
            },
            repo_name: if subs.is_empty() { None } else { Some(bkey) },
            repos,
            target_path,
            columns,
            missing_columns: missing,
            card_count: board.card_count,
        });
    }

    let mut workdir_keys: Vec<&String> = workdirs.keys().collect();
    workdir_keys.sort();
    let mut unlinked_repos = Vec::new();
    for wname in workdir_keys {
        if board_keys.contains(wname) {
            continue;
        }
        let subs = &workdirs[wname];
        let wpath = if subs.len() == 1 {
            path_text(&subs[0].1)
        } else {
            parent_text(&subs[0].1)
        };
        unlinked_repos.push(UnlinkedRepo {
            name: wname.clone(),
            path: wpath,
            repos: subs.iter().map(|(name, _)| name.clone()).collect(),
        });
    }

    BoardsOverview {
        boards: board_rows,
        unlinked_repos,
        repos_root: path_text(&config.repos_root),
        tasks_root: path_text(&config.tasks_root),
        standard_columns: STANDARD_COLUMNS
            .iter()
            .map(|column| (*column).to_string())
            .collect(),
        error,
    }
}
