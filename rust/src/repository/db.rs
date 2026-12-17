//! Board queries and the Phase-2 writes.
//!
//! SQL mirrors `providers/sqlite.py` (`list_boards`, `board_snapshot`,
//! `card_detail`, `post_user_comment`, `move_card`) so the same SQLite file
//! serves both backends. Reads open `SQLITE_OPEN_READ_ONLY`; the writers
//! (`add_comment`, `move_card`) run on their own read-write connection.

use std::collections::HashMap;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::Duration;

use rusqlite::{Connection, OpenFlags, OptionalExtension};

use crate::api::{
    Attachment, BoardSnapshot, BoardSummary, CardCore, CardDetail, Checklist, ChecklistItem,
    Column, Comment, DetailCard, Label, LinkRef, SnapshotCard,
};
use crate::markdown::markdown_to_html;

/// Imported boards may still carry the retired lists; snapshots hide them
/// (`sqlite.py:58`, `board_snapshot`).
const RETIRED_LISTS: &str = "lower(trim(l.name)) IN ('auditing', 'flagged')";
const INLINE_IMAGES: [&str; 5] = [
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/avif",
];

#[derive(Debug)]
pub enum DbError {
    /// Python's `ValueError` branch: 400 with the message.
    Value(String),
    /// Python's `KeyError` branch: 404 with `str(exc)`, the repr of the message.
    Key(String),
    Db(rusqlite::Error),
    /// An `OSError` from attachment storage; `_kanban_error` maps it to 500.
    Io(std::io::Error),
}

impl From<rusqlite::Error> for DbError {
    fn from(err: rusqlite::Error) -> Self {
        DbError::Db(err)
    }
}

impl From<std::io::Error> for DbError {
    fn from(err: std::io::Error) -> Self {
        DbError::Io(err)
    }
}

/// The provider's `user_username` default (`sqlite.py:365`); never env-driven.
const USER_USERNAME: &str = "you";

pub fn open(path: &Path) -> rusqlite::Result<Connection> {
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.busy_timeout(Duration::from_millis(5000))?;
    Ok(conn)
}

/// Read-write open for the write routes (`_connect`, `sqlite.py:437-451`), with
/// the provider's pragmas. No `CREATE`: a missing board file stays missing, so a
/// write can never seed a stray database.
pub fn open_rw(path: &Path) -> rusqlite::Result<Connection> {
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.busy_timeout(Duration::from_millis(5000))?;
    conn.execute_batch("PRAGMA foreign_keys=ON; PRAGMA journal_mode=WAL;")?;
    Ok(conn)
}

/// `_secure_db_files` (`sqlite.py:452-458`): the board and its WAL sidecars stay
/// `0600`, as the provider leaves them after a commit.
pub fn secure_db_files(path: &Path) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;

        for suffix in ["", "-wal", "-shm"] {
            let target = PathBuf::from(format!("{}{suffix}", path.display()));
            if target.exists() {
                let _ = std::fs::set_permissions(&target, std::fs::Permissions::from_mode(0o600));
            }
        }
    }
    #[cfg(not(unix))]
    let _ = path;
}

/// `post_user_comment` (`sqlite.py:1215-1226`) inside `_write`'s
/// `BEGIN IMMEDIATE` / `COMMIT` (`sqlite.py:472-482`). Touches nothing else: no
/// card timestamp, no board metadata, no label.
pub fn add_comment(conn: &Connection, card_id: &str, text: &str) -> Result<(), DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match insert_comment(conn, card_id, text) {
        Ok(()) => {
            conn.execute_batch("COMMIT")?;
            Ok(())
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn insert_comment(conn: &Connection, card_id: &str, text: &str) -> Result<(), DbError> {
    let exists = conn
        .query_row(
            "SELECT 1 FROM cards c JOIN boards b ON b.id = c.board_id \
             JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [card_id],
            |_| Ok(()),
        )
        .optional()?
        .is_some();
    if !exists {
        // `_ensure_card` (`sqlite.py:633-637`) raises ValueError -> 400.
        return Err(DbError::Value(format!("card {card_id} not found")));
    }
    let now = now_iso();
    conn.execute(
        "INSERT INTO comments \
            (id, card_id, body_text, body_raw, author_kind, author_username, \
             created_at, updated_at) \
         VALUES (?1, ?2, ?3, ?3, 'human', ?4, ?5, ?5)",
        rusqlite::params![new_id(), card_id, text, USER_USERNAME, now],
    )?;
    Ok(())
}

/// `kanban._link` (`kanban.py:736-754`) plus the provider's `add_card_link` /
/// `remove_card_link` (`sqlite.py:1101-1136`) inside `_write`'s `BEGIN IMMEDIATE`
/// / `COMMIT`, then the detail re-read `kanban.card` takes (`kanban.py:462-481`).
///
/// `card_id` is the blocked side and `blocker_id` the card it waits for, like
/// Python's `add_card_link(bid, cid)`. Removal never probes the graph and never
/// reports whether a row went (`sqlite.py:1130-1136`).
pub fn link_card(
    conn: &Connection,
    card_id: &str,
    blocker_id: &str,
    add: bool,
    attachments_dir: &Path,
) -> Result<CardDetail, DbError> {
    validate_card_link(conn, card_id, blocker_id)?;
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match write_card_link(conn, blocker_id, card_id, add) {
        Ok(()) => conn.execute_batch("COMMIT")?,
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err);
        }
    }
    card(conn, card_id, attachments_dir)
}

/// The `_link` checks (`kanban.py:739-744`): id syntax, self link, then both
/// cards resolve on the same board.
fn validate_card_link(conn: &Connection, card_id: &str, blocker_id: &str) -> Result<(), DbError> {
    // `_ID_RE.fullmatch` on both ids is one "unknown card", checked before the
    // self-link test.
    if !crate::api::valid_card_id(card_id) || !crate::api::valid_card_id(blocker_id) {
        return Err(DbError::Value("unknown card".to_string()));
    }
    if card_id == blocker_id {
        return Err(DbError::Value("self link".to_string()));
    }
    // `_link_task` resolves each side, then the board.
    let blocked_board = link_card_board(conn, card_id)?;
    let blocker_board = link_card_board(conn, blocker_id)?;
    if blocked_board != blocker_board {
        return Err(DbError::Value("cross board".to_string()));
    }
    Ok(())
}

/// The `get_task` lookup behind `_link_task` (`sqlite.py:971-979`): a card the
/// board and list joins cannot resolve is "unknown card".
fn link_card_board(conn: &Connection, card_id: &str) -> Result<String, DbError> {
    conn.query_row(
        "SELECT c.board_id FROM cards c JOIN boards b ON b.id = c.board_id \
         JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
        [card_id],
        |row| row.get(0),
    )
    .optional()?
    .ok_or_else(|| DbError::Value("unknown card".to_string()))
}

/// `kanban.upload_attachment` (`kanban.py:1163-1249`) plus the provider's
/// `upload_attachment` (`sqlite.py:1675-1756`): sanitize the name, give an
/// extensionless name the suffix its MIME type implies, store the bytes under
/// `<attachments_dir>/<id[:2]>/<id>`, then insert the `attachments` row in one
/// `BEGIN IMMEDIATE` transaction.
///
/// The caller has already enforced the size cap and `_ID_RE`. `header_mime` is
/// the request's `Content-Type`, which Python only uses to pick the suffix for
/// an extensionless name; the stored MIME type comes from the name suffix, then
/// the magic bytes (`sqlite.py:173-203`).
pub fn upload_attachment(
    conn: &Connection,
    card_id: &str,
    raw_name: &str,
    data: &[u8],
    header_mime: &str,
    attachments_dir: &Path,
) -> Result<Attachment, DbError> {
    let name = upload_name(raw_name, header_mime);
    // `display_name = (raw_name or path.name)[:128]` (`sqlite.py:1690`): the row
    // and the response carry the truncated name, the temp path keeps the full
    // one, so the suffix lookup still sees the whole extension.
    let display_name: String = name.chars().take(128).collect();
    let mime_type =
        resolve_attachment_mime(&name, &display_name, &data[..data.len().min(SNIFF_BYTES)]);
    let id = new_id();
    let parent = attachments_dir.join(&id[..2]);
    // `sqlite.py:382`: the provider secures the root at construction, which this
    // skeleton has no equivalent of, so a fresh store is created `0700` here.
    ensure_directory(attachments_dir)?;
    ensure_directory(&parent)?;
    let final_path = parent.join(&id);
    write_attachment_file(&parent, &final_path, &id, data)?;
    // Python stores `str(Path(...))`, absolute when the configured dir is.
    let storage_path = final_path.to_string_lossy().into_owned();
    if let Err(err) = insert_attachment(
        conn,
        card_id,
        &id,
        &display_name,
        &mime_type,
        data.len(),
        &storage_path,
    ) {
        // `sqlite.py:1743-1747`: a failed row write leaves no orphan file.
        let _ = std::fs::remove_file(&final_path);
        return Err(err);
    }
    Ok(Attachment {
        is_image: is_inline_image(&mime_type),
        url: format!("/api/kanban/attachment?id={id}"),
        mime: mime_type,
        id,
        name: display_name,
        size_bytes: data.len() as i64,
    })
}

fn insert_attachment(
    conn: &Connection,
    card_id: &str,
    id: &str,
    name: &str,
    mime_type: &str,
    size_bytes: usize,
    storage_path: &str,
) -> Result<(), DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let result = (|| {
        let exists = conn
            .query_row(
                "SELECT 1 FROM cards c JOIN boards b ON b.id = c.board_id \
                 JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
                [card_id],
                |_| Ok(()),
            )
            .optional()?
            .is_some();
        if !exists {
            // `_ensure_card` (`sqlite.py:633-637`) raises ValueError -> 400.
            return Err(DbError::Value(format!("card {card_id} not found")));
        }
        conn.execute(
            "INSERT INTO attachments \
                (id, card_id, name, kind, url, mime_type, size_bytes, storage_path, created_at) \
             VALUES (?1, ?2, ?3, 'file', '', ?4, ?5, ?6, ?7)",
            rusqlite::params![
                id,
                card_id,
                name,
                mime_type,
                size_bytes as i64,
                storage_path,
                now_iso()
            ],
        )?;
        Ok(())
    })();
    match result {
        Ok(()) => {
            conn.execute_batch("COMMIT")?;
            Ok(())
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

/// `BuiltinBoard.attachment_bytes` (`sqlite.py:1758-1790`): the stored bytes
/// for an attachment id, its MIME type, and the download filename.
pub fn attachment_bytes(
    conn: &Connection,
    attachment_id: &str,
    max_bytes: i64,
    attachments_dir: &Path,
) -> Result<Option<(Vec<u8>, String, String)>, DbError> {
    let aid = py_strip(attachment_id);
    if !crate::api::valid_card_id(aid) {
        return Err(DbError::Value("invalid attachment id".into()));
    }
    let row = conn
        .query_row(
            "SELECT kind, name, mime_type, size_bytes, storage_path \
             FROM attachments WHERE id = ?1",
            [aid],
            |row| {
                Ok((
                    row.get::<_, Option<String>>(0)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(2)?.unwrap_or_default(),
                    row.get::<_, Option<i64>>(3)?.unwrap_or(0),
                    row.get::<_, Option<String>>(4)?.unwrap_or_default(),
                ))
            },
        )
        .optional()?;
    let Some((kind, name, stored, size_bytes, storage_path)) = row else {
        return Ok(None);
    };
    if kind != "file" {
        return Ok(None);
    }
    // Python checks the row's size before touching the filesystem.
    if size_bytes > max_bytes {
        return Err(DbError::Value(
            "attachment exceeds the maximum allowed size".into(),
        ));
    }
    let Ok(data) = std::fs::read(attachment_path(&storage_path, attachments_dir)) else {
        return Ok(None);
    };
    if data.len() as i64 > max_bytes {
        return Err(DbError::Value(
            "attachment exceeds the maximum allowed size".into(),
        ));
    }
    let stored = py_strip(&stored);
    // `_resolve_attachment_mime(name, stored, head=...)` has no path on the read
    // side, so the magic bytes come before the display-name suffix.
    let head = &data[..data.len().min(SNIFF_BYTES)];
    let mime_type = if !is_generic_mime(stored) {
        stored.to_string()
    } else if let Some(mime) = sniff_content_bytes(head, &name) {
        mime.to_string()
    } else if let Some(mime) = guess_mime_from_name(&name) {
        mime.to_string()
    } else {
        "application/octet-stream".to_string()
    };
    let filename = if name.is_empty() {
        aid.to_string()
    } else {
        name
    };
    Ok(Some((data, mime_type, filename)))
}

/// `_ensure_directory` (`sqlite.py:426-431`): `mkdir -p` then `chmod 0700`.
/// Python swallows a chmod `OSError` (the directory still exists), so a mode
/// the filesystem refuses must not fail the upload either. Not reachable in a
/// test without a filesystem that rejects chmod, so the swallow is asserted by
/// inspection only.
fn ensure_directory(path: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(path)?;
    if let Err(err) = set_mode(path, 0o700) {
        tracing::warn!(
            path = %path.display(),
            %err,
            "attachments directory could not be chmod 0700"
        );
    }
    Ok(())
}

/// `mkstemp` + `fsync` + `os.chmod` + `os.replace` (`sqlite.py:1703-1717`). The
/// temp file lives in the destination dir so the rename stays atomic; a failure
/// removes it and Python never fsyncs the directory.
fn write_attachment_file(
    parent: &Path,
    final_path: &Path,
    id: &str,
    data: &[u8],
) -> std::io::Result<()> {
    let mut temp_path = PathBuf::new();
    let mut opened = None;
    for attempt in 0..100 {
        let candidate = parent.join(format!(".{id}.{attempt}"));
        match std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&candidate)
        {
            Ok(file) => {
                temp_path = candidate;
                opened = Some(file);
                break;
            }
            Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(err),
        }
    }
    let Some(mut file) = opened else {
        return Err(std::io::Error::other(
            "could not create an attachment temp file",
        ));
    };
    let written = file
        .write_all(data)
        .and_then(|()| file.flush())
        .and_then(|()| file.sync_all());
    drop(file);
    let result = written
        .and_then(|()| set_mode(&temp_path, 0o600))
        .and_then(|()| std::fs::rename(&temp_path, final_path))
        .and_then(|()| set_mode(final_path, 0o600));
    if result.is_err() {
        let _ = std::fs::remove_file(&temp_path);
    }
    result
}

fn set_mode(path: &Path, mode: u32) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;

        std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))
    }
    #[cfg(not(unix))]
    {
        let _ = (path, mode);
        Ok(())
    }
}

/// `kanban._sanitize_filename` (`kanban.py:1150-1161`): basename, drop control
/// characters, strip whitespace and dots, then cap the extension at 16 and the
/// whole name at 120 code points.
pub(crate) fn sanitize_filename(raw: &str) -> String {
    let slashed = raw.replace('\\', "/");
    let base = slashed.rsplit('/').next().unwrap_or("");
    let cleaned: String = base
        .chars()
        .filter(|ch| !matches!(*ch as u32, 0x00..=0x1f | 0x7f))
        .collect();
    let base = py_strip(&cleaned).trim_matches('.');
    if base.is_empty() {
        return "attachment".to_string();
    }
    let (mut stem, mut ext) = python_splitext(base);
    if stem.is_empty() {
        stem = base.to_string();
        ext = String::new();
    }
    let ext: String = ext.chars().take(16).collect();
    let keep = 120usize.saturating_sub(ext.chars().count()).max(1);
    let stem: String = stem.chars().take(keep).collect();
    let stem = py_strip(&stem);
    let stem = if stem.is_empty() { "attachment" } else { stem };
    format!("{stem}{ext}")
}

/// `kanban.upload_attachment`'s extensionless-name step (`kanban.py:1190-1201`):
/// when the request `Content-Type` names a real type, append the extension
/// `mimetypes.guess_extension` picks for it so the provider can infer the MIME.
fn upload_name(raw_name: &str, header_mime: &str) -> String {
    let mut name = sanitize_filename(raw_name);
    if !python_splitext(&name).1.is_empty() {
        return name;
    }
    let header = header_mime.trim().to_lowercase();
    let base_type = header.split(';').next().unwrap_or("").trim();
    if !is_generic_mime(base_type)
        && let Some(extension) = guess_extension(base_type)
    {
        name.push_str(extension);
    }
    name
}

/// `_resolve_attachment_mime` (`sqlite.py:173-203`) with `stored = ""`: the
/// source path suffix wins, then the magic bytes, then the display name.
fn resolve_attachment_mime(path_name: &str, display_name: &str, head: &[u8]) -> String {
    if let Some(mime) = guess_mime_from_name(path_name) {
        return mime.to_string();
    }
    if let Some(mime) = sniff_content_bytes(head, display_name) {
        return mime.to_string();
    }
    if let Some(mime) = guess_mime_from_name(display_name) {
        return mime.to_string();
    }
    "application/octet-stream".to_string()
}

/// `_guess_mime_from_name` (`sqlite.py:161-170`): a generic guess (`.bin` and
/// friends) carries no information, so it falls through to sniffing.
fn guess_mime_from_name(name: &str) -> Option<&'static str> {
    if name.is_empty() {
        return None;
    }
    let mime = guess_type(name)?;
    (!is_generic_mime(mime)).then_some(mime)
}

/// `mimetypes.guess_type(name)[0]` (`mimetypes.py`): compound suffixes
/// (`.tgz` -> `.tar.gz`), then the case-sensitive encoding suffix, then a
/// case-insensitive type lookup. Only the type is needed here.
fn guess_type(name: &str) -> Option<&'static str> {
    let mut base = name.to_string();
    let mut ext = python_splitext(&base).1;
    loop {
        let lower = ext.to_lowercase();
        let Some(mapped) = SUFFIX_MAP
            .iter()
            .find(|(suffix, _)| *suffix == lower)
            .map(|(_, mapped)| *mapped)
        else {
            break;
        };
        base = format!("{}{mapped}", python_splitext(&base).0);
        ext = python_splitext(&base).1;
    }
    if ENCODINGS.contains(&ext.as_str()) {
        base = python_splitext(&base).0;
        ext = python_splitext(&base).1;
    }
    let ext = ext.to_lowercase();
    let key = ext.strip_prefix('.')?;
    TYPES
        .iter()
        .find(|(suffix, _)| *suffix == key)
        .map(|(_, mime)| *mime)
}

/// `mimetypes.guess_extension(type)`: the first suffix Python's builtin map
/// associates with the (lowercased) type.
fn guess_extension(mime: &str) -> Option<&'static str> {
    let lowered = mime.to_lowercase();
    EXTENSIONS
        .iter()
        .find(|(name, _)| *name == lowered)
        .map(|(_, ext)| *ext)
}

/// `os.path.splitext` for a name: everything from the last dot that is not the
/// first character of the final path component (`".bashrc"` has no extension).
fn python_splitext(name: &str) -> (String, String) {
    let start = name.rfind('/').map_or(0, |index| index + 1);
    match name[start..].rfind('.') {
        Some(offset) if offset > 0 => {
            let index = start + offset;
            (name[..index].to_string(), name[index..].to_string())
        }
        _ => (name.to_string(), String::new()),
    }
}

/// `mimetypes._suffix_map_default`: compound suffixes Python expands first.
const SUFFIX_MAP: [(&str, &str); 6] = [
    (".svgz", ".svg.gz"),
    (".tgz", ".tar.gz"),
    (".taz", ".tar.gz"),
    (".tz", ".tar.gz"),
    (".tbz2", ".tar.bz2"),
    (".txz", ".tar.xz"),
];

/// `mimetypes._encodings_map_default`: encoding suffixes stripped before the
/// type lookup, matched case-sensitively like Python.
const ENCODINGS: [&str; 5] = [".gz", ".Z", ".bz2", ".xz", ".br"];

/// Python's builtin `mimetypes.types_map` (suffix without the dot -> type).
///
/// shortcut: only the 154 builtin entries are listed; a host's
/// `/etc/mime.types` (which Python's `mimetypes.init` also loads, overriding 37
/// of them and adding ~1450 suffixes) is not read. Both maps agree on every
/// inline raster type and on every common document suffix (`.txt`, `.pdf`,
/// `.md`, `.csv`, `.zip`, `.json`, ...). Upgrade if a parity corpus needs a
/// suffix only the system file defines (`.docx`, `.xlsx`, `.heic`).
const TYPES: &[(&str, &str)] = &[
    ("3g2", "audio/3gpp2"),
    ("3gp", "audio/3gpp"),
    ("3gpp", "audio/3gpp"),
    ("3gpp2", "audio/3gpp2"),
    ("a", "application/octet-stream"),
    ("aac", "audio/aac"),
    ("adts", "audio/aac"),
    ("ai", "application/postscript"),
    ("aif", "audio/x-aiff"),
    ("aifc", "audio/x-aiff"),
    ("aiff", "audio/x-aiff"),
    ("ass", "audio/aac"),
    ("au", "audio/basic"),
    ("avi", "video/x-msvideo"),
    ("avif", "image/avif"),
    ("bat", "text/plain"),
    ("bcpio", "application/x-bcpio"),
    ("bin", "application/octet-stream"),
    ("bmp", "image/bmp"),
    ("c", "text/plain"),
    ("cdf", "application/x-netcdf"),
    ("cpio", "application/x-cpio"),
    ("csh", "application/x-csh"),
    ("css", "text/css"),
    ("csv", "text/csv"),
    ("dll", "application/octet-stream"),
    ("doc", "application/msword"),
    ("dot", "application/msword"),
    ("dvi", "application/x-dvi"),
    ("eml", "message/rfc822"),
    ("eps", "application/postscript"),
    ("etx", "text/x-setext"),
    ("exe", "application/octet-stream"),
    ("gif", "image/gif"),
    ("gtar", "application/x-gtar"),
    ("h", "text/plain"),
    ("h5", "application/x-hdf5"),
    ("hdf", "application/x-hdf"),
    ("heic", "image/heic"),
    ("heif", "image/heif"),
    ("htm", "text/html"),
    ("html", "text/html"),
    ("ico", "image/vnd.microsoft.icon"),
    ("ief", "image/ief"),
    ("jpe", "image/jpeg"),
    ("jpeg", "image/jpeg"),
    ("jpg", "image/jpeg"),
    ("js", "text/javascript"),
    ("json", "application/json"),
    ("ksh", "text/plain"),
    ("latex", "application/x-latex"),
    ("loas", "audio/aac"),
    ("m1v", "video/mpeg"),
    ("m3u", "application/vnd.apple.mpegurl"),
    ("m3u8", "application/vnd.apple.mpegurl"),
    ("man", "application/x-troff-man"),
    ("markdown", "text/markdown"),
    ("md", "text/markdown"),
    ("me", "application/x-troff-me"),
    ("mht", "message/rfc822"),
    ("mhtml", "message/rfc822"),
    ("mif", "application/x-mif"),
    ("mjs", "text/javascript"),
    ("mov", "video/quicktime"),
    ("movie", "video/x-sgi-movie"),
    ("mp2", "audio/mpeg"),
    ("mp3", "audio/mpeg"),
    ("mp4", "video/mp4"),
    ("mpa", "video/mpeg"),
    ("mpe", "video/mpeg"),
    ("mpeg", "video/mpeg"),
    ("mpg", "video/mpeg"),
    ("ms", "application/x-troff-ms"),
    ("n3", "text/n3"),
    ("nc", "application/x-netcdf"),
    ("nq", "application/n-quads"),
    ("nt", "application/n-triples"),
    ("nws", "message/rfc822"),
    ("o", "application/octet-stream"),
    ("obj", "application/octet-stream"),
    ("oda", "application/oda"),
    ("opus", "audio/opus"),
    ("p12", "application/x-pkcs12"),
    ("p7c", "application/pkcs7-mime"),
    ("pbm", "image/x-portable-bitmap"),
    ("pdf", "application/pdf"),
    ("pfx", "application/x-pkcs12"),
    ("pgm", "image/x-portable-graymap"),
    ("pl", "text/plain"),
    ("png", "image/png"),
    ("pnm", "image/x-portable-anymap"),
    ("pot", "application/vnd.ms-powerpoint"),
    ("ppa", "application/vnd.ms-powerpoint"),
    ("ppm", "image/x-portable-pixmap"),
    ("pps", "application/vnd.ms-powerpoint"),
    ("ppt", "application/vnd.ms-powerpoint"),
    ("ps", "application/postscript"),
    ("pwz", "application/vnd.ms-powerpoint"),
    ("py", "text/x-python"),
    ("pyc", "application/x-python-code"),
    ("pyo", "application/x-python-code"),
    ("qt", "video/quicktime"),
    ("ra", "audio/x-pn-realaudio"),
    ("ram", "application/x-pn-realaudio"),
    ("ras", "image/x-cmu-raster"),
    ("rdf", "application/xml"),
    ("rgb", "image/x-rgb"),
    ("roff", "application/x-troff"),
    ("rst", "text/x-rst"),
    ("rtf", "text/rtf"),
    ("rtx", "text/richtext"),
    ("sgm", "text/x-sgml"),
    ("sgml", "text/x-sgml"),
    ("sh", "application/x-sh"),
    ("shar", "application/x-shar"),
    ("snd", "audio/basic"),
    ("so", "application/octet-stream"),
    ("src", "application/x-wais-source"),
    ("srt", "text/plain"),
    ("sv4cpio", "application/x-sv4cpio"),
    ("sv4crc", "application/x-sv4crc"),
    ("svg", "image/svg+xml"),
    ("swf", "application/x-shockwave-flash"),
    ("t", "application/x-troff"),
    ("tar", "application/x-tar"),
    ("tcl", "application/x-tcl"),
    ("tex", "application/x-tex"),
    ("texi", "application/x-texinfo"),
    ("texinfo", "application/x-texinfo"),
    ("tif", "image/tiff"),
    ("tiff", "image/tiff"),
    ("tr", "application/x-troff"),
    ("trig", "application/trig"),
    ("tsv", "text/tab-separated-values"),
    ("txt", "text/plain"),
    ("ustar", "application/x-ustar"),
    ("vcf", "text/x-vcard"),
    ("vtt", "text/vtt"),
    ("wasm", "application/wasm"),
    ("wav", "audio/x-wav"),
    ("webm", "video/webm"),
    ("webmanifest", "application/manifest+json"),
    ("webp", "image/webp"),
    ("wiz", "application/msword"),
    ("wsdl", "application/xml"),
    ("xbm", "image/x-xbitmap"),
    ("xlb", "application/vnd.ms-excel"),
    ("xls", "application/vnd.ms-excel"),
    ("xml", "text/xml"),
    ("xpdl", "application/xml"),
    ("xpm", "image/x-xpixmap"),
    ("xsl", "application/xml"),
    ("xwd", "image/x-xwindowdump"),
    ("zip", "application/zip"),
];

/// `mimetypes.guess_extension` over the same builtin map: the first extension
/// Python associates with each type (dict order matters: `image/jpeg` -> `.jpg`).
const EXTENSIONS: &[(&str, &str)] = &[
    ("application/json", ".json"),
    ("application/manifest+json", ".webmanifest"),
    ("application/msword", ".doc"),
    ("application/n-quads", ".nq"),
    ("application/n-triples", ".nt"),
    ("application/octet-stream", ".bin"),
    ("application/oda", ".oda"),
    ("application/pdf", ".pdf"),
    ("application/pkcs7-mime", ".p7c"),
    ("application/postscript", ".ps"),
    ("application/trig", ".trig"),
    ("application/vnd.apple.mpegurl", ".m3u"),
    ("application/vnd.ms-excel", ".xls"),
    ("application/vnd.ms-powerpoint", ".ppt"),
    ("application/wasm", ".wasm"),
    ("application/x-bcpio", ".bcpio"),
    ("application/x-cpio", ".cpio"),
    ("application/x-csh", ".csh"),
    ("application/x-dvi", ".dvi"),
    ("application/x-gtar", ".gtar"),
    ("application/x-hdf", ".hdf"),
    ("application/x-hdf5", ".h5"),
    ("application/x-latex", ".latex"),
    ("application/x-mif", ".mif"),
    ("application/x-netcdf", ".cdf"),
    ("application/x-pkcs12", ".p12"),
    ("application/x-pn-realaudio", ".ram"),
    ("application/x-python-code", ".pyc"),
    ("application/x-sh", ".sh"),
    ("application/x-shar", ".shar"),
    ("application/x-shockwave-flash", ".swf"),
    ("application/x-sv4cpio", ".sv4cpio"),
    ("application/x-sv4crc", ".sv4crc"),
    ("application/x-tar", ".tar"),
    ("application/x-tcl", ".tcl"),
    ("application/x-tex", ".tex"),
    ("application/x-texinfo", ".texi"),
    ("application/x-troff", ".roff"),
    ("application/x-troff-man", ".man"),
    ("application/x-troff-me", ".me"),
    ("application/x-troff-ms", ".ms"),
    ("application/x-ustar", ".ustar"),
    ("application/x-wais-source", ".src"),
    ("application/xml", ".xsl"),
    ("application/zip", ".zip"),
    ("audio/3gpp", ".3gp"),
    ("audio/3gpp2", ".3g2"),
    ("audio/aac", ".aac"),
    ("audio/basic", ".au"),
    ("audio/mpeg", ".mp3"),
    ("audio/opus", ".opus"),
    ("audio/x-aiff", ".aif"),
    ("audio/x-pn-realaudio", ".ra"),
    ("audio/x-wav", ".wav"),
    ("image/avif", ".avif"),
    ("image/bmp", ".bmp"),
    ("image/gif", ".gif"),
    ("image/heic", ".heic"),
    ("image/heif", ".heif"),
    ("image/ief", ".ief"),
    ("image/jpeg", ".jpg"),
    ("image/png", ".png"),
    ("image/svg+xml", ".svg"),
    ("image/tiff", ".tiff"),
    ("image/vnd.microsoft.icon", ".ico"),
    ("image/webp", ".webp"),
    ("image/x-cmu-raster", ".ras"),
    ("image/x-portable-anymap", ".pnm"),
    ("image/x-portable-bitmap", ".pbm"),
    ("image/x-portable-graymap", ".pgm"),
    ("image/x-portable-pixmap", ".ppm"),
    ("image/x-rgb", ".rgb"),
    ("image/x-xbitmap", ".xbm"),
    ("image/x-xpixmap", ".xpm"),
    ("image/x-xwindowdump", ".xwd"),
    ("message/rfc822", ".eml"),
    ("text/css", ".css"),
    ("text/csv", ".csv"),
    ("text/html", ".html"),
    ("text/javascript", ".js"),
    ("text/markdown", ".md"),
    ("text/n3", ".n3"),
    ("text/plain", ".txt"),
    ("text/richtext", ".rtx"),
    ("text/rtf", ".rtf"),
    ("text/tab-separated-values", ".tsv"),
    ("text/vtt", ".vtt"),
    ("text/x-python", ".py"),
    ("text/x-rst", ".rst"),
    ("text/x-setext", ".etx"),
    ("text/x-sgml", ".sgm"),
    ("text/x-vcard", ".vcf"),
    ("text/xml", ".xml"),
    ("video/mp4", ".mp4"),
    ("video/mpeg", ".mpeg"),
    ("video/quicktime", ".mov"),
    ("video/webm", ".webm"),
    ("video/x-msvideo", ".avi"),
    ("video/x-sgi-movie", ".movie"),
];

/// `add_card_link` (`sqlite.py:1101-1128`): the cycle probe and the insert share
/// the caller's write transaction, so two concurrent adds cannot store a cycle.
/// The probe asks whether the blocked card already (transitively) blocks the
/// blocker, walking `card_links` exactly like Python's recursive CTE.
fn write_card_link(
    conn: &Connection,
    blocker_id: &str,
    blocked_id: &str,
    add: bool,
) -> Result<(), DbError> {
    if !add {
        conn.execute(
            "DELETE FROM card_links WHERE blocker_id = ?1 AND blocked_id = ?2",
            rusqlite::params![blocker_id, blocked_id],
        )?;
        return Ok(());
    }
    let cycle = conn
        .query_row(
            "WITH RECURSIVE blockers(id) AS ( \
                SELECT blocker_id FROM card_links WHERE blocked_id = ?1 \
                UNION \
                SELECT cl.blocker_id FROM card_links cl \
                JOIN blockers ON cl.blocked_id = blockers.id \
             ) SELECT 1 FROM blockers WHERE id = ?2",
            rusqlite::params![blocker_id, blocked_id],
            |_| Ok(()),
        )
        .optional()?
        .is_some();
    if cycle {
        return Err(DbError::Value("cycle".to_string()));
    }
    conn.execute(
        "INSERT OR IGNORE INTO card_links(blocker_id, blocked_id, created_at) \
         VALUES (?1, ?2, ?3)",
        rusqlite::params![blocker_id, blocked_id, now_iso()],
    )?;
    Ok(())
}

/// The provider's default `65536`: a move with no drop position
/// (`sqlite.py:2257`) and the first card of an empty list (`sqlite.py:2227`).
const DEFAULT_POSITION: f64 = 65536.0;

/// `move_card` (`sqlite.py:2251-2270`) inside `_write`'s `BEGIN IMMEDIATE` /
/// `COMMIT` (`sqlite.py:472-482`). A card or list that does not resolve, or a
/// list on another board, is a `false` result (still committed, like Python's
/// normal exit from the `with` block), not an error.
pub fn move_card(
    conn: &Connection,
    card_id: &str,
    list_id: &str,
    position: Option<f64>,
) -> Result<bool, DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match update_move(conn, card_id, list_id, position.unwrap_or(DEFAULT_POSITION)) {
        Ok(moved) => {
            conn.execute_batch("COMMIT")?;
            Ok(moved)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

/// Column name of a card, for the post-move enqueue decision
/// (`kanban.py:872-880` reads `card_detail(...).card.list_name`).
pub fn card_list_name(conn: &Connection, card_id: &str) -> Result<Option<String>, DbError> {
    let name = conn
        .query_row(
            "SELECT l.name FROM cards c JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [card_id],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()?
        .flatten();
    Ok(name)
}

/// Whether a card currently sits in a Done/closed list, matching `Task.done`.
pub fn card_list_done(conn: &Connection, card_id: &str) -> Result<bool, DbError> {
    let row: Option<(Option<String>, Option<String>)> = conn
        .query_row(
            "SELECT l.name, l.type FROM cards c \
             JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [card_id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    Ok(row.is_some_and(|(name, list_type)| {
        py_strip(&name.unwrap_or_default()).to_lowercase() == "done"
            || list_type.as_deref() == Some("closed")
    }))
}

fn update_move(
    conn: &Connection,
    card_id: &str,
    list_id: &str,
    position: f64,
) -> Result<bool, DbError> {
    let card_board: Option<String> = conn
        .query_row(
            "SELECT board_id FROM cards WHERE id = ?1",
            [card_id],
            |row| row.get(0),
        )
        .optional()?;
    let list_board: Option<String> = conn
        .query_row(
            "SELECT board_id FROM lists WHERE id = ?1",
            [list_id],
            |row| row.get(0),
        )
        .optional()?;
    let (Some(card_board), Some(list_board)) = (card_board, list_board) else {
        return Ok(false);
    };
    if card_board != list_board {
        return Ok(false);
    }
    let changed = conn.execute(
        "UPDATE cards SET list_id = ?, position = ?, updated_at = ? WHERE id = ?",
        rusqlite::params![list_id, position, now_iso(), card_id],
    )?;
    Ok(changed > 0)
}

/// `BuiltinBoard.edit_card` (`sqlite.py:2279-2330`) inside `_write`'s
/// `BEGIN IMMEDIATE` / `COMMIT` (`sqlite.py:472-482`), then the detail re-read
/// `kanban.edit_card` returns (`kanban.py:571-573`).
pub fn edit_card(
    conn: &Connection,
    card_id: &str,
    title: Option<&str>,
    description: Option<&str>,
    attachments_dir: &Path,
) -> Result<CardDetail, DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match update_card(conn, card_id, title, description) {
        Ok(()) => {
            conn.execute_batch("COMMIT")?;
            card(conn, card_id, attachments_dir)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn update_card(
    conn: &Connection,
    card_id: &str,
    title: Option<&str>,
    description: Option<&str>,
) -> Result<(), DbError> {
    let name = match title {
        Some(title) => {
            let name = py_strip(title);
            if name.is_empty() {
                return Err(DbError::Value("card title cannot be empty".to_string()));
            }
            Some(name.to_string())
        }
        None => None,
    };
    let old: Option<Option<String>> = conn
        .query_row(
            "SELECT description FROM cards WHERE id = ?1",
            [card_id],
            |row| row.get(0),
        )
        .optional()?;
    let Some(old) = old else {
        return Err(DbError::Value(format!("card {card_id} not found")));
    };
    let mut fields: Vec<(&str, String)> = Vec::new();
    if let Some(name) = name {
        fields.push(("title", name));
    }
    if let Some(description) = description {
        // `sqlite.py:2306-2313`: every session tag in the new text is dropped,
        // and the footer already on the row is re-attached exactly as written.
        let clean = strip_session_tags(description);
        let value = match trailing_session_tag(old.as_deref().unwrap_or("")) {
            Some((_, tag, _)) if clean.is_empty() => tag,
            Some((_, tag, _)) => format!("{clean}\n\n{tag}"),
            None => clean,
        };
        fields.push(("description", value));
    }
    if fields.is_empty() {
        // `sqlite.py:2314-2315`; unreachable through HTTP (`server.py:1163`).
        return Err(DbError::Value(
            "title or description is required".to_string(),
        ));
    }
    let assignments = fields
        .iter()
        .map(|(column, _)| format!("{column} = ?"))
        .collect::<Vec<_>>()
        .join(", ");
    let mut values: Vec<rusqlite::types::Value> = fields
        .into_iter()
        .map(|(_, value)| rusqlite::types::Value::from(value))
        .collect();
    values.push(now_iso().into());
    values.push(card_id.to_string().into());
    conn.execute(
        &format!("UPDATE cards SET {assignments}, updated_at = ? WHERE id = ?"),
        rusqlite::params_from_iter(values),
    )?;
    Ok(())
}

/// `provider.create_card` (`sqlite.py:2203-2249`) plus the label attach loop of
/// `kanban.create_card` (`kanban.py:508-545`), inside `_write`'s
/// `BEGIN IMMEDIATE` / `COMMIT` (`sqlite.py:472-482`). The returned card is the
/// re-read detail snapshot Python takes after the labels were attached.
#[allow(clippy::too_many_arguments)]
pub fn create_card(
    conn: &Connection,
    board_id: &str,
    list_id: &str,
    title: &str,
    description: &str,
    labels: &[(String, String)],
    blocker_ids: &[String],
    attachments_dir: &Path,
) -> Result<DetailCard, DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let created = insert_card(conn, board_id, list_id, title, description).and_then(|card_id| {
        attach_labels(conn, board_id, &card_id, labels)?;
        for blocker_id in blocker_ids {
            validate_card_link(conn, &card_id, blocker_id)?;
            write_card_link(conn, blocker_id, &card_id, true)?;
        }
        Ok(card_id)
    });
    let card_id = match created {
        Ok(card_id) => {
            conn.execute_batch("COMMIT")?;
            card_id
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err);
        }
    };
    // `kanban.create_card` re-reads the card so the UI sees the labels.
    Ok(card(conn, &card_id, attachments_dir)?.card)
}

fn insert_card(
    conn: &Connection,
    board_id: &str,
    list_id: &str,
    title: &str,
    description: &str,
) -> Result<String, DbError> {
    let target: Option<String> = conn
        .query_row(
            "SELECT board_id FROM lists WHERE id = ?1",
            [list_id],
            |row| row.get(0),
        )
        .optional()?;
    if target.as_deref() != Some(board_id) {
        // `sqlite.py:2218-2219`: an unknown list and a foreign list are one error.
        return Err(DbError::Value(
            "list does not belong to the requested board".to_string(),
        ));
    }
    let (count, max): (i64, Option<f64>) = conn.query_row(
        "SELECT COUNT(*), MAX(position) FROM cards WHERE list_id = ?1",
        [list_id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    // `sqlite.py:2220-2227`: an empty list starts at 65536, a used one at MAX+1.
    let position = if count > 0 {
        max.unwrap_or(0.0) + 1.0
    } else {
        DEFAULT_POSITION
    };
    let card_id = new_id();
    let now = now_iso();
    conn.execute(
        "INSERT INTO cards \
            (id, board_id, list_id, title, description, position, created_at, updated_at) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?7)",
        rusqlite::params![
            card_id,
            board_id,
            list_id,
            title,
            description,
            position,
            now
        ],
    )?;
    Ok(card_id)
}

/// `add_label` (`sqlite.py:1246-1291`): reuse the board label matching
/// case-insensitively, else create it a `65536` step past the board's last one,
/// then attach it (idempotently) to the card.
fn attach_labels(
    conn: &Connection,
    board_id: &str,
    card_id: &str,
    labels: &[(String, String)],
) -> Result<(), DbError> {
    for (title, color) in labels {
        let existing: Option<String> = conn
            .query_row(
                "SELECT id FROM labels WHERE board_id = ?1 AND lower(title) = lower(?2)",
                rusqlite::params![board_id, title],
                |row| row.get(0),
            )
            .optional()?;
        let label_id = match existing {
            Some(label_id) => label_id,
            None => {
                let label_id = new_id();
                let max_pos: Option<f64> = conn.query_row(
                    "SELECT MAX(position) FROM labels WHERE board_id = ?1",
                    [board_id],
                    |row| row.get(0),
                )?;
                let position = max_pos.unwrap_or(0.0) + 65536.0;
                let now = now_iso();
                conn.execute(
                    "INSERT INTO labels \
                        (id, board_id, title, color, position, created_at, updated_at) \
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)",
                    rusqlite::params![label_id, board_id, title, color, position, now],
                )?;
                label_id
            }
        };
        conn.execute(
            "INSERT OR IGNORE INTO card_labels(card_id, label_id, created_at) \
             VALUES (?1, ?2, ?3)",
            rusqlite::params![card_id, label_id, now_iso()],
        )?;
    }
    Ok(())
}

/// The provider's `4f7cff` default when an attach carries no color
/// (`kanban.py:704`).
const DEFAULT_LABEL_COLOR: &str = "4f7cff";
const BRIDGE_LABEL_ERROR: &str = "bridge-managed labels cannot be edited from the board";

/// `_BRIDGE_LABEL_RE` (`kanban.py:682-684`): run metadata and audit state the
/// bridge owns, so the board may neither attach, detach, rename nor delete them.
fn is_bridge_label(title: &str) -> bool {
    // shortcut: `re.IGNORECASE` also folds a few exotic Unicode letters that
    // `str.lower` leaves alone (`ſession:`), so those spellings are not caught.
    // Upgrade only if a board ships such a title.
    let lowered = title.to_lowercase();
    lowered.starts_with("model:")
        || lowered.starts_with("session:")
        || lowered.starts_with("access:")
        || lowered.starts_with("audit:")
        || lowered == "audited"
        || lowered == "audit-request"
}

/// `_label_title` (`kanban.py:687-693`): stripped, non-empty, at most 128 code
/// points. The bridge-name rules are separate, like Python's.
fn label_title(raw: &str) -> Result<String, DbError> {
    let title = py_strip(raw);
    if title.is_empty() {
        return Err(DbError::Value("label title is required".to_string()));
    }
    if title.chars().count() > 128 {
        return Err(DbError::Value("label title is too long".to_string()));
    }
    Ok(title.to_string())
}

/// The attach/detach guard (`kanban.py:702,719`): only the bridge's own names.
fn guard_bridge_label(title: &str) -> Result<(), DbError> {
    if is_bridge_label(title) {
        return Err(DbError::Value(BRIDGE_LABEL_ERROR.to_string()));
    }
    Ok(())
}

/// `_guard_label_title`: renaming or deleting a board label may not touch a
/// bridge-managed name or the trigger.
fn guard_label_title(title: &str, trigger_label: &str) -> Result<(), DbError> {
    let current = py_strip(title);
    let lowered = current.to_lowercase();
    if is_bridge_label(current) || lowered == py_strip(trigger_label).to_lowercase() {
        return Err(DbError::Value(BRIDGE_LABEL_ERROR.to_string()));
    }
    Ok(())
}

/// `_label_color` (`kanban.py:772-779`): an optional `#` and 3, 4, 6 or 8 hex
/// digits, or empty to clear the color; the stripped text is stored verbatim.
fn label_color(raw: &str) -> Result<String, DbError> {
    let color = py_strip(raw);
    let digits = color.strip_prefix('#').unwrap_or(color);
    if color.is_empty() {
        return Ok(String::new());
    }
    if !matches!(digits.len(), 3 | 4 | 6 | 8) || !digits.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(DbError::Value("invalid label color".to_string()));
    }
    Ok(color.to_string())
}

/// `kanban.add_label` (`kanban.py:696-710`) and the provider's `add_label`
/// (`sqlite.py:1246-1291`) inside `_write`'s `BEGIN IMMEDIATE` / `COMMIT`.
///
/// Only a newly created label and the `card_labels` link get a fresh
/// `created_at`: an attached existing label and the card's own timestamps are
/// untouched. Adding the trigger label is what makes Python enqueue a run
/// (`kanban.py:706-708`); the job queue stays in the Python runner.
pub fn add_label(
    conn: &Connection,
    card_id: &str,
    title: &str,
    color: Option<&str>,
    attachments_dir: &Path,
) -> Result<CardDetail, DbError> {
    if !crate::api::valid_card_id(card_id) {
        return Err(DbError::Value("invalid card_id".to_string()));
    }
    let label_title = label_title(title)?;
    guard_bridge_label(&label_title)?;
    // `str(color or "").strip() or "4f7cff"` (`kanban.py:704`): attaching does
    // not validate the board color format.
    let color = py_strip(color.unwrap_or(""));
    let label_color = if color.is_empty() {
        DEFAULT_LABEL_COLOR
    } else {
        color
    };
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match attach_card_label(conn, card_id, &label_title, label_color) {
        Ok(()) => conn.execute_batch("COMMIT")?,
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err);
        }
    }
    card(conn, card_id, attachments_dir)
}

/// The `_ensure_card` + `add_label` body of [`add_label`] (`sqlite.py:633-637`).
fn attach_card_label(
    conn: &Connection,
    card_id: &str,
    title: &str,
    color: &str,
) -> Result<(), DbError> {
    let board_id: Option<String> = conn
        .query_row(
            "SELECT c.board_id FROM cards c JOIN boards b ON b.id = c.board_id \
             JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [card_id],
            |row| row.get(0),
        )
        .optional()?;
    let Some(board_id) = board_id else {
        return Err(DbError::Value(format!("card {card_id} not found")));
    };
    attach_labels(
        conn,
        &board_id,
        card_id,
        &[(title.to_string(), color.to_string())],
    )
}

/// `kanban.remove_label` (`kanban.py:713-726`) and the provider's
/// `remove_labels` (`sqlite.py:1324-1336`) inside `_write`'s transaction: the
/// case-insensitively matching labels are detached, the board label rows stay,
/// and no timestamp moves.
pub fn remove_label(
    conn: &Connection,
    card_id: &str,
    title: &str,
    attachments_dir: &Path,
) -> Result<CardDetail, DbError> {
    if !crate::api::valid_card_id(card_id) {
        return Err(DbError::Value("invalid card_id".to_string()));
    }
    let label_title = label_title(title)?;
    guard_bridge_label(&label_title)?;
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match detach_card_labels(conn, card_id, &label_title) {
        Ok(()) => conn.execute_batch("COMMIT")?,
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err);
        }
    }
    card(conn, card_id, attachments_dir)
}

fn detach_card_labels(conn: &Connection, card_id: &str, title: &str) -> Result<(), DbError> {
    // `get_task` (`sqlite.py:971-979`) resolves the card before the detach.
    let exists = conn
        .query_row(
            "SELECT 1 FROM cards c JOIN boards b ON b.id = c.board_id \
             JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [card_id],
            |_| Ok(()),
        )
        .optional()?
        .is_some();
    if !exists {
        return Err(DbError::Value(format!("card {card_id} not found")));
    }
    let mut stmt = conn.prepare(
        "SELECT lb.id, lb.title FROM card_labels cl JOIN labels lb ON lb.id = cl.label_id \
         WHERE cl.card_id = ?1 ORDER BY lb.position, lb.id",
    )?;
    let rows = stmt
        .query_map([card_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, Option<String>>(1)?.unwrap_or_default(),
            ))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);
    let wanted = title.to_lowercase();
    for (label_id, label_title) in rows {
        if py_strip(&label_title).to_lowercase() != wanted {
            continue;
        }
        conn.execute(
            "DELETE FROM card_labels WHERE card_id = ?1 AND label_id = ?2",
            rusqlite::params![card_id, label_id],
        )?;
    }
    Ok(())
}

/// `kanban.edit_label` (`kanban.py:807-826`) and the provider's `edit_label`
/// (`sqlite.py:1351-1386`) inside `_write`'s transaction.
///
/// Order matters: the row is resolved first (404), then the new title/color are
/// validated, then the bridge guards run, then a rename may not collide with
/// another label. `updated_at` is bumped on every accepted edit.
pub fn edit_label(
    conn: &Connection,
    label_id: &str,
    title: Option<&str>,
    color: Option<&str>,
    trigger_label: &str,
) -> Result<Label, DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match update_label(conn, label_id, title, color, trigger_label) {
        Ok(label) => {
            conn.execute_batch("COMMIT")?;
            Ok(label)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn update_label(
    conn: &Connection,
    label_id: &str,
    title: Option<&str>,
    color: Option<&str>,
    trigger_label: &str,
) -> Result<Label, DbError> {
    let current: Option<(String, String)> = conn
        .query_row(
            "SELECT board_id, title FROM labels WHERE id = ?1",
            [label_id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                ))
            },
        )
        .optional()?;
    // `kanban.label` (`kanban.py:802-804`) raises the KeyError that becomes 404.
    let Some((board_id, current_title)) = current else {
        return Err(DbError::Key(format!("label {label_id} not found")));
    };
    let mut fields: Vec<(&str, String)> = Vec::new();
    if let Some(title) = title {
        fields.push(("title", label_title(title)?));
    }
    if let Some(color) = color {
        fields.push(("color", label_color(color)?));
    }
    if fields.is_empty() {
        // `kanban.py:818-819`; unreachable through HTTP (`server.py:1200-1201`).
        return Err(DbError::Value("title or color is required".to_string()));
    }
    guard_label_title(&current_title, trigger_label)?;
    // A rename must not mint a bridge-managed name the bridge would trust later.
    if let Some((_, new_title)) = fields.iter().find(|(name, _)| *name == "title") {
        guard_label_title(new_title, trigger_label)?;
        // Case-only renames are legal; any other collision hits
        // `idx_labels_board_title`, so it is reported as a clear ValueError.
        if new_title.to_lowercase() != py_strip(&current_title).to_lowercase() {
            let clash = conn
                .query_row(
                    "SELECT 1 FROM labels WHERE board_id = ?1 AND id != ?2 \
                     AND lower(trim(title)) = ?3",
                    rusqlite::params![board_id, label_id, new_title.to_lowercase()],
                    |_| Ok(()),
                )
                .optional()?
                .is_some();
            if clash {
                return Err(DbError::Value(
                    "a label with that name already exists".to_string(),
                ));
            }
        }
    }
    let assignments = fields
        .iter()
        .map(|(name, _)| format!("{name} = ?"))
        .collect::<Vec<_>>()
        .join(", ");
    let mut values: Vec<rusqlite::types::Value> = fields
        .into_iter()
        .map(|(_, value)| rusqlite::types::Value::from(value))
        .collect();
    values.push(now_iso().into());
    values.push(label_id.to_string().into());
    conn.execute(
        &format!("UPDATE labels SET {assignments}, updated_at = ? WHERE id = ?"),
        rusqlite::params_from_iter(values),
    )?;
    label_row(conn, label_id)
}

/// `kanban.delete_label` (`kanban.py:829-836`) and the provider's `delete_label`
/// (`sqlite.py:1388-1399`) inside `_write`'s transaction.
pub fn delete_label(conn: &Connection, label_id: &str, trigger_label: &str) -> Result<(), DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match delete_label_row(conn, label_id, trigger_label) {
        Ok(()) => {
            conn.execute_batch("COMMIT")?;
            Ok(())
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn delete_label_row(conn: &Connection, label_id: &str, trigger_label: &str) -> Result<(), DbError> {
    let title: Option<Option<String>> = conn
        .query_row(
            "SELECT title FROM labels WHERE id = ?1",
            [label_id],
            |row| row.get(0),
        )
        .optional()?;
    let Some(title) = title else {
        return Err(DbError::Key(format!("label {label_id} not found")));
    };
    guard_label_title(&title.unwrap_or_default(), trigger_label)?;
    // The schema cascades, but detaching explicitly mirrors the provider.
    conn.execute("DELETE FROM card_labels WHERE label_id = ?1", [label_id])?;
    conn.execute("DELETE FROM labels WHERE id = ?1", [label_id])?;
    Ok(())
}

/// `BuiltinBoard.delete_card` (`sqlite.py:1063-1090`) inside `_write`'s
/// `BEGIN IMMEDIATE` / `COMMIT`: collect non-empty attachment paths before the
/// cascading row delete, commit, then unlink files only if a card row went.
pub fn delete_card(
    conn: &Connection,
    card_id: &str,
    attachments_dir: &Path,
) -> Result<bool, DbError> {
    let tid = py_strip(card_id);
    if tid.is_empty() {
        return Err(DbError::Value("invalid card id".to_string()));
    }
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let result = (|| -> Result<(bool, Vec<String>), DbError> {
        let mut stmt = conn.prepare(
            "SELECT storage_path FROM attachments \
             WHERE card_id = ?1 AND storage_path != ''",
        )?;
        let paths = stmt
            .query_map([tid], |row| row.get::<_, Option<String>>(0))?
            .collect::<Result<Vec<_>, _>>()?
            .into_iter()
            .map(|path| path.unwrap_or_default())
            .collect::<Vec<_>>();
        drop(stmt);
        let deleted = conn.execute("DELETE FROM cards WHERE id = ?1", [tid])? > 0;
        Ok((deleted, paths))
    })();
    match result {
        Ok((deleted, paths)) => {
            conn.execute_batch("COMMIT")?;
            if !deleted {
                return Ok(false);
            }
            for storage_path in paths {
                unlink_attachment_file(&storage_path, attachments_dir);
            }
            Ok(true)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

/// `_attachment_path` + `_unlink_attachment_file` (`sqlite.py:1631-1667`):
/// resolve against the store, refuse empty/base/outside paths (including
/// symlink escapes), ignore a missing file, then rmdir the prefix dir best
/// effort. Never fails the delete.
fn unlink_attachment_file(storage_path: &str, attachments_dir: &Path) {
    let raw = py_strip(storage_path);
    if raw.is_empty() {
        return;
    }
    let Ok(base) = std::fs::canonicalize(attachments_dir) else {
        tracing::warn!(
            path = %attachments_dir.display(),
            "attachment cleanup: could not resolve attachments directory"
        );
        return;
    };
    let raw_path = PathBuf::from(raw);
    let joined = if raw_path.is_absolute() {
        raw_path
    } else {
        attachments_dir.join(raw_path)
    };
    let path = match std::fs::canonicalize(&joined) {
        Ok(path) => path,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return,
        Err(err) => {
            tracing::warn!(
                path = %joined.display(),
                %err,
                "attachment cleanup: could not resolve path"
            );
            return;
        }
    };
    if path == base || !path.starts_with(&base) {
        tracing::warn!(
            base = %base.display(),
            path = %path.display(),
            "attachment cleanup: refusing path outside attachments store"
        );
        return;
    }
    match std::fs::remove_file(&path) {
        Ok(()) => {}
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return,
        Err(err) => {
            tracing::warn!(path = %path.display(), %err, "attachment cleanup: could not remove file");
            return;
        }
    }
    if let Some(parent) = path.parent() {
        // Per-attachment prefix dirs hold siblings; rmdir is a no-op unless empty.
        let _ = std::fs::remove_dir(parent);
    }
}

/// The provider's `label` row (`sqlite.py:1338-1349`) as the API returns it.
fn label_row(conn: &Connection, label_id: &str) -> Result<Label, DbError> {
    conn.query_row(
        "SELECT id, title, color FROM labels WHERE id = ?1",
        [label_id],
        |row| {
            Ok(Label {
                id: row.get(0)?,
                title: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                color: row.get::<_, Option<String>>(2)?.unwrap_or_default(),
            })
        },
    )
    .optional()?
    .ok_or_else(|| DbError::Key(format!("label {label_id} not found")))
}

/// `_new_id` (`sqlite.py:98-116`): a 19-digit monotonic id from `time_ns`.
fn new_id() -> String {
    static LAST_ID: Mutex<u128> = Mutex::new(0);

    let mut last = LAST_ID.lock().unwrap_or_else(|err| err.into_inner());
    let mut value = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|elapsed| elapsed.as_nanos())
        .unwrap_or(0);
    if value <= *last {
        value = *last + 1;
    }
    *last = value;
    let mut text = value.to_string();
    while text.len() < 19 {
        value *= 10;
        text = value.to_string();
    }
    text.truncate(19);
    text
}

/// `_now` (`sqlite.py:109-110`): UTC ISO-8601, seconds precision, `Z` suffix.
fn now_iso() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|elapsed| elapsed.as_secs())
        .unwrap_or(0);
    let (year, month, day) = civil_from_days((secs / 86_400) as i64);
    let rem = secs % 86_400;
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    )
}

/// Howard Hinnant's `civil_from_days` (days since 1970-01-01 -> y/m/d).
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (yoe as i64 + era * 400 + i64::from(month <= 2), month, day)
}

/// `BuiltinBoard.create_board` (`sqlite.py:917-967`) inside `_write`'s
/// `BEGIN IMMEDIATE` / `COMMIT` (`sqlite.py:472-482`).
///
/// The board, its columns and the default labels (`_default_labels`,
/// `sqlite.py:732-734`) land in one transaction; the provider commits and
/// secures the board file after (`db::secure_db_files` is the caller's job).
pub fn create_board(
    conn: &Connection,
    name: &str,
    columns: &[&str],
    trigger_label: &str,
    public_url: &str,
) -> Result<BoardSummary, DbError> {
    let board_name = py_strip(name);
    if board_name.is_empty() {
        return Err(DbError::Value("board name is required".to_string()));
    }
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let created = (|| -> Result<BoardSummary, DbError> {
        let now = now_iso();
        let board_id = new_id();
        let max_board_pos: f64 =
            conn.query_row("SELECT COALESCE(MAX(position), 0) FROM boards", [], |row| {
                row.get(0)
            })?;
        conn.execute(
            "INSERT INTO boards(id, name, position, created_at, updated_at) \
             VALUES (?1, ?2, ?3, ?4, ?4)",
            rusqlite::params![board_id, board_name, max_board_pos + 65536.0, now],
        )?;

        let mut clean_columns = Vec::new();
        for (index, column) in columns.iter().enumerate() {
            let column_name = py_strip(column);
            if column_name.is_empty() {
                continue;
            }
            let list_type = if column_name.to_lowercase() == "done" {
                "closed"
            } else {
                "active"
            };
            conn.execute(
                "INSERT INTO lists \
                    (id, board_id, name, type, position, created_at, updated_at) \
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)",
                rusqlite::params![
                    new_id(),
                    board_id,
                    column_name,
                    list_type,
                    ((index + 1) * 65536) as f64,
                    now
                ],
            )?;
            clean_columns.push(column_name.to_string());
        }

        // `_seed_labels` (`sqlite.py:755-787`): existing titles are read once,
        // then the trigger label (`4f7cff`) is appended at `MAX(position) + 65536`.
        let trigger = if trigger_label.is_empty() {
            "ai"
        } else {
            trigger_label
        };
        let defaults = [(trigger, "4f7cff")];
        let mut stmt = conn.prepare("SELECT title FROM labels WHERE board_id = ?1")?;
        let existing: std::collections::HashSet<String> = stmt
            .query_map([board_id.as_str()], |row| row.get::<_, String>(0))?
            .collect::<Result<Vec<_>, _>>()?
            .into_iter()
            .map(|title| py_strip(&title).to_lowercase())
            .collect();
        drop(stmt);
        let max_label_pos: f64 = conn.query_row(
            "SELECT COALESCE(MAX(position), 0) FROM labels WHERE board_id = ?1",
            [board_id.as_str()],
            |row| row.get(0),
        )?;
        let mut position = max_label_pos.trunc() as i64;
        for (title, color) in defaults {
            if existing.contains(&py_strip(title).to_lowercase()) {
                continue;
            }
            position += 65536;
            conn.execute(
                "INSERT INTO labels \
                    (id, board_id, title, color, position, created_at, updated_at) \
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)",
                rusqlite::params![new_id(), board_id, title, color, position as f64, now],
            )?;
        }

        Ok(BoardSummary {
            url: board_url(public_url, &board_id),
            id: board_id,
            name: board_name.to_string(),
            columns: clean_columns,
            card_count: 0,
        })
    })();
    match created {
        Ok(board) => {
            conn.execute_batch("COMMIT")?;
            Ok(board)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

pub fn boards(conn: &Connection, public_url: &str) -> Result<Vec<BoardSummary>, DbError> {
    let mut stmt = conn.prepare("SELECT id, name FROM boards ORDER BY position, id")?;
    let rows = stmt
        .query_map([], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut out = Vec::with_capacity(rows.len());
    for (id, name) in rows {
        let columns = list_names(conn, &id)?;
        let card_count = card_count(conn, &id)?;
        out.push(BoardSummary {
            url: board_url(public_url, &id),
            id,
            name: name.unwrap_or_default(),
            columns,
            card_count,
        });
    }
    Ok(out)
}

pub fn board(
    conn: &Connection,
    board_id: &str,
    trigger_label: &str,
    build_id: &str,
) -> Result<BoardSnapshot, DbError> {
    let head = conn
        .query_row(
            "SELECT id, name FROM boards WHERE id = ?1",
            [board_id],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?)),
        )
        .optional()?;
    let Some((id, name)) = head else {
        return Err(DbError::Value(format!("board {board_id} not found")));
    };
    let bid = id.as_str();

    let mut stmt = conn.prepare(&format!(
        "SELECT l.id, l.name, l.type FROM lists l \
         WHERE l.board_id = ?1 AND l.type IN ('active', 'closed') \
           AND NOT ({RETIRED_LISTS}) ORDER BY l.position, l.id"
    ))?;
    let columns = stmt
        .query_map([bid], |row| {
            Ok(Column {
                id: row.get(0)?,
                name: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                list_type: row
                    .get::<_, Option<String>>(2)?
                    .unwrap_or_else(|| "active".to_string()),
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut stmt = conn.prepare(
        "SELECT id, title, color FROM labels WHERE board_id = ?1 \
         ORDER BY lower(title), id",
    )?;
    let labels = stmt
        .query_map([bid], |row| {
            Ok(Label {
                id: row.get(0)?,
                title: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                color: row.get::<_, Option<String>>(2)?.unwrap_or_default(),
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut stmt = conn.prepare(&format!(
        "SELECT c.id, c.title, c.description, c.list_id, l.name, l.type, c.position \
         FROM cards c JOIN boards b ON b.id = c.board_id JOIN lists l ON l.id = c.list_id \
         WHERE c.board_id = ?1 AND l.type IN ('active', 'closed') \
           AND NOT ({RETIRED_LISTS}) \
         ORDER BY l.position, l.id, c.position, c.id"
    ))?;
    let rows = stmt
        .query_map([bid], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, Option<String>>(1)?,
                row.get::<_, Option<String>>(2)?,
                row.get::<_, String>(3)?,
                row.get::<_, Option<String>>(4)?,
                row.get::<_, Option<String>>(5)?,
                row.get::<_, f64>(6)?,
            ))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut labels_by_card = card_labels(conn, bid)?;
    let mut counts = comment_counts(conn, bid)?;
    let mut link_maps = link_maps(conn, bid)?;

    let mut cards = Vec::with_capacity(rows.len());
    for (id, title, description, list_id, list_name, list_type, position) in rows {
        let core = card_core(
            id.clone(),
            title,
            description,
            list_id,
            list_name,
            list_type,
            position,
            labels_by_card.remove(&id).unwrap_or_default(),
            counts.remove(&id).unwrap_or(0),
        );
        cards.push(SnapshotCard {
            core,
            blocked_by: link_maps.blocked_by.remove(&id).unwrap_or_default(),
            blocks: link_maps.blocks.remove(&id).unwrap_or_default(),
            // Live run state is not ported in Phase 1a (`kanban.py:156`).
            active: None,
        });
    }

    Ok(BoardSnapshot {
        id,
        name: name.unwrap_or_default(),
        mode: String::new(),
        columns,
        labels,
        cards,
        trigger_label: trigger_label.to_string(),
        build_id: build_id.to_string(),
    })
}

pub fn card(
    conn: &Connection,
    card_id: &str,
    attachments_dir: &Path,
) -> Result<CardDetail, DbError> {
    let row = conn
        .query_row(
            "SELECT c.id, c.title, c.description, c.list_id, l.name, l.type, c.position, \
                    c.board_id, b.name \
             FROM cards c JOIN boards b ON b.id = c.board_id \
             JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [card_id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, Option<String>>(1)?,
                    row.get::<_, Option<String>>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, Option<String>>(4)?,
                    row.get::<_, Option<String>>(5)?,
                    row.get::<_, f64>(6)?,
                    row.get::<_, String>(7)?,
                    row.get::<_, Option<String>>(8)?,
                ))
            },
        )
        .optional()?;
    let Some((
        id,
        title,
        description,
        list_id,
        list_name,
        list_type,
        position,
        board_id,
        board_name,
    )) = row
    else {
        return Err(DbError::Value(format!("card {card_id} not found")));
    };

    let comment_count: i64 = conn.query_row(
        "SELECT COUNT(*) FROM comments WHERE card_id = ?1",
        [card_id],
        |row| row.get(0),
    )?;
    let core = card_core(
        id.clone(),
        title,
        description,
        list_id,
        list_name,
        list_type,
        position,
        label_dicts(conn, card_id)?,
        comment_count,
    );
    let body_html = markdown_to_html(&core.description);

    let mut stmt = conn.prepare(
        "SELECT id, body_text, author_kind, author_username, created_at FROM comments \
         WHERE card_id = ?1 ORDER BY created_at, seq",
    )?;
    let comments = stmt
        .query_map([card_id], |row| {
            let body_text = row.get::<_, Option<String>>(1)?.unwrap_or_default();
            let is_bot = row
                .get::<_, Option<String>>(2)?
                .unwrap_or_default()
                .eq_ignore_ascii_case("bot");
            let author = row.get::<_, Option<String>>(3)?.unwrap_or_default();
            Ok(Comment {
                id: row.get(0)?,
                is_self: if author.is_empty() {
                    None
                } else {
                    Some(!is_bot)
                },
                author,
                is_bot,
                body_html: markdown_to_html(body_text.trim()),
                body_text: body_text.trim().to_string(),
                created_at: row.get::<_, Option<String>>(4)?.unwrap_or_default(),
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut stmt =
        conn.prepare("SELECT id, name FROM checklists WHERE card_id = ?1 ORDER BY position, id")?;
    let checklist_rows = stmt
        .query_map([card_id], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);
    let mut checklists = Vec::with_capacity(checklist_rows.len());
    for (checklist_id, name) in checklist_rows {
        let mut stmt = conn.prepare(
            "SELECT id, text, done FROM checklist_items WHERE checklist_id = ?1 \
             ORDER BY position, id",
        )?;
        let items = stmt
            .query_map([&checklist_id], |row| {
                Ok(ChecklistItem {
                    id: row.get(0)?,
                    text: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                    done: row.get::<_, i64>(2)? != 0,
                })
            })?
            .collect::<Result<Vec<_>, _>>()?;
        checklists.push(Checklist {
            name: name.unwrap_or_default(),
            items,
        });
    }

    let mut stmt = conn.prepare(
        "SELECT id, name, mime_type, size_bytes, storage_path FROM attachments \
         WHERE card_id = ?1 ORDER BY created_at, id",
    )?;
    let attachments = stmt
        .query_map([card_id], |row| {
            let id = row.get::<_, String>(0)?;
            let name = row.get::<_, Option<String>>(1)?.unwrap_or_default();
            let stored = row.get::<_, Option<String>>(2)?.unwrap_or_default();
            let storage_path = row.get::<_, Option<String>>(4)?.unwrap_or_default();
            let mime = effective_mime(&name, &stored, &storage_path, attachments_dir);
            Ok(Attachment {
                is_image: is_inline_image(&mime),
                url: format!("/api/kanban/attachment?id={id}"),
                mime,
                id,
                name,
                size_bytes: row.get::<_, i64>(3)?,
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut link_maps = link_maps(conn, &board_id)?;
    let blocked_by = link_maps.blocked_by.remove(&id).unwrap_or_default();
    let blocks = link_maps.blocks.remove(&id).unwrap_or_default();

    let runs = match core.session_id.clone() {
        Some(session_id) => vec![serde_json::json!({
            "session_id": session_id,
            "kind": "session",
            "status": "attached",
            "active": false,
        })],
        None => Vec::new(),
    };

    Ok(CardDetail {
        card: DetailCard {
            core,
            body_html,
            comments,
            checklists,
            attachments,
            blocked_by,
            blocks,
            // Live run state and the run journal are not ported in Phase 1a.
            active: None,
            last_run_status: None,
        },
        runs,
        workspace: None,
        board_name: board_name.unwrap_or_default(),
    })
}

fn list_names(conn: &Connection, board_id: &str) -> Result<Vec<String>, DbError> {
    let mut stmt = conn.prepare(&format!(
        "SELECT l.name FROM lists l WHERE l.board_id = ?1 AND l.type IN ('active', 'closed') \
           AND NOT ({RETIRED_LISTS}) ORDER BY l.position, l.id"
    ))?;
    let rows = stmt
        .query_map([board_id], |row| row.get::<_, Option<String>>(0))?
        .collect::<Result<Vec<_>, _>>()?;
    Ok(rows
        .into_iter()
        .map(|name| name.unwrap_or_default())
        .collect())
}

fn card_count(conn: &Connection, board_id: &str) -> Result<i64, DbError> {
    let sql = format!(
        "SELECT COUNT(*) FROM cards c JOIN lists l ON l.id = c.list_id \
         WHERE c.board_id = ?1 AND l.type IN ('active', 'closed') \
           AND NOT ({RETIRED_LISTS})"
    );
    Ok(conn.query_row(&sql, [board_id], |row| row.get(0))?)
}

pub(crate) fn label_dicts(conn: &Connection, card_id: &str) -> Result<Vec<Label>, DbError> {
    let mut stmt = conn.prepare(
        "SELECT lb.id, lb.title, lb.color FROM card_labels cl \
         JOIN labels lb ON lb.id = cl.label_id WHERE cl.card_id = ?1 \
         ORDER BY lb.position, lb.id",
    )?;
    let labels = stmt
        .query_map([card_id], |row| {
            Ok(Label {
                id: row.get(0)?,
                title: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                color: row.get::<_, Option<String>>(2)?.unwrap_or_default(),
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    Ok(labels)
}

fn card_labels(conn: &Connection, board_id: &str) -> Result<HashMap<String, Vec<Label>>, DbError> {
    let mut stmt = conn.prepare(
        "SELECT cl.card_id, lb.id, lb.title, lb.color FROM card_labels cl \
         JOIN labels lb ON lb.id = cl.label_id JOIN cards c ON c.id = cl.card_id \
         WHERE c.board_id = ?1 ORDER BY cl.card_id, lb.position, lb.id",
    )?;
    let mut out: HashMap<String, Vec<Label>> = HashMap::new();
    let rows = stmt.query_map([board_id], |row| {
        Ok((
            row.get::<_, String>(0)?,
            Label {
                id: row.get(1)?,
                title: row.get::<_, Option<String>>(2)?.unwrap_or_default(),
                color: row.get::<_, Option<String>>(3)?.unwrap_or_default(),
            },
        ))
    })?;
    for row in rows {
        let (card_id, label) = row?;
        out.entry(card_id).or_default().push(label);
    }
    Ok(out)
}

fn comment_counts(conn: &Connection, board_id: &str) -> Result<HashMap<String, i64>, DbError> {
    let mut stmt = conn.prepare(
        "SELECT cm.card_id, COUNT(*) FROM comments cm JOIN cards c ON c.id = cm.card_id \
         WHERE c.board_id = ?1 GROUP BY cm.card_id",
    )?;
    let rows = stmt.query_map([board_id], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?))
    })?;
    let mut out = HashMap::new();
    for row in rows {
        let (card_id, count) = row?;
        out.insert(card_id, count);
    }
    Ok(out)
}

#[derive(Default)]
struct LinkMaps {
    blocked_by: HashMap<String, Vec<LinkRef>>,
    blocks: HashMap<String, Vec<LinkRef>>,
}

fn link_maps(conn: &Connection, board_id: &str) -> Result<LinkMaps, DbError> {
    let mut stmt = conn.prepare(
        "SELECT cl.blocker_id, cl.blocked_id, b.title, bl.name, bl.type, d.title, dl.name, dl.type \
         FROM card_links cl JOIN cards b ON b.id = cl.blocker_id \
         JOIN lists bl ON bl.id = b.list_id JOIN cards d ON d.id = cl.blocked_id \
         JOIN lists dl ON dl.id = d.list_id \
         WHERE b.board_id = ?1 AND d.board_id = ?1 \
         ORDER BY cl.created_at, cl.blocker_id, cl.blocked_id",
    )?;
    let mut maps = LinkMaps::default();
    let rows = stmt.query_map([board_id], |row| {
        Ok((
            row.get::<_, String>(0)?,
            row.get::<_, String>(1)?,
            LinkRef {
                id: row.get(0)?,
                title: row.get::<_, Option<String>>(2)?.unwrap_or_default(),
                list_name: row.get::<_, Option<String>>(3)?.unwrap_or_default(),
                done: link_done(
                    row.get::<_, Option<String>>(3)?.as_deref(),
                    row.get::<_, Option<String>>(4)?.as_deref(),
                ),
            },
            LinkRef {
                id: row.get(1)?,
                title: row.get::<_, Option<String>>(5)?.unwrap_or_default(),
                list_name: row.get::<_, Option<String>>(6)?.unwrap_or_default(),
                done: link_done(
                    row.get::<_, Option<String>>(6)?.as_deref(),
                    row.get::<_, Option<String>>(7)?.as_deref(),
                ),
            },
        ))
    })?;
    for row in rows {
        let (blocker_id, blocked_id, blocker, blocked) = row?;
        maps.blocked_by.entry(blocked_id).or_default().push(blocker);
        maps.blocks.entry(blocker_id).or_default().push(blocked);
    }
    Ok(maps)
}

fn link_done(list_name: Option<&str>, list_type: Option<&str>) -> bool {
    list_name
        .map(|name| name.trim().to_lowercase() == "done")
        .unwrap_or(false)
        || list_type == Some("closed")
}

#[allow(clippy::too_many_arguments)]
fn card_core(
    id: String,
    title: Option<String>,
    description: Option<String>,
    list_id: String,
    list_name: Option<String>,
    list_type: Option<String>,
    position: f64,
    labels: Vec<Label>,
    comment_count: i64,
) -> CardCore {
    let (description, session_id) = split_session(description.as_deref().unwrap_or(""));
    let list_name = list_name.unwrap_or_default().trim().to_string();
    let done = list_name.to_lowercase() == "done" || list_type.as_deref() == Some("closed");
    let index: String = id
        .chars()
        .rev()
        .take(4)
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .collect();
    CardCore {
        has_session: session_id.is_some(),
        session_id,
        id,
        title: title.unwrap_or_default(),
        description,
        comment_count,
        list_id,
        list_name,
        position,
        index,
        done,
        labels,
    }
}

/// Split the trailing `<!-- <provider>-session:<id> -->` footer
/// (`sqlite.py:86-96,216-221`).
pub(crate) fn split_session(raw: &str) -> (String, Option<String>) {
    match parse_session_footer(raw) {
        Some((description, session_id)) => (description, Some(session_id)),
        None => (py_strip(raw).to_string(), None),
    }
}

fn parse_session_footer(raw: &str) -> Option<(String, String)> {
    let (description, _tag, session) = trailing_session_tag(raw)?;
    Some((description, session))
}

/// The trailing footer of `SESSION_TAG_RE` (`sqlite.py:86-88`) as
/// `(description before it, the tag text, its session id)`.
fn trailing_session_tag(raw: &str) -> Option<(String, String, String)> {
    let trimmed = py_rstrip(raw);
    let body = trimmed.strip_suffix("-->")?;
    let start = body.rfind("<!--")?;
    let inner = py_strip(&body[start + 4..]);
    let (provider, session) = inner.split_once("-session:")?;
    let provider_ok = provider.len() <= 32
        && provider.starts_with(|c: char| c.is_ascii_alphabetic())
        && provider
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-');
    let session = py_strip(session);
    let session_ok = !session.is_empty()
        && session
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'));
    if !provider_ok || !session_ok {
        return None;
    }
    Some((
        py_rstrip(&raw[..start]).to_string(),
        raw[start..trimmed.len()].to_string(),
        session.to_string(),
    ))
}

/// `_strip_session_tags` (`sqlite.py:224-225`): every session tag removed, then
/// the result right-stripped.
fn strip_session_tags(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(start) = rest.find("<!--") {
        out.push_str(&rest[..start]);
        match session_tag_at(&rest[start..]) {
            Some(length) => rest = &rest[start + length..],
            None => {
                out.push_str("<!--");
                rest = &rest[start + 4..];
            }
        }
    }
    out.push_str(rest);
    py_rstrip(&out).to_string()
}

/// Match length of `SESSION_TAG_ANYWHERE_RE` (`sqlite.py:89-91`) at `raw`:
/// `<!--\s*[A-Za-z][A-Za-z0-9_-]{0,31}-session:[A-Za-z0-9._-]+\s*-->`.
fn session_tag_at(raw: &str) -> Option<usize> {
    let rest = raw.strip_prefix("<!--")?;
    let mut index = raw.len() - rest.len() + skip_space(rest);
    let provider = class_run(&raw[index..], |ch| {
        ch.is_ascii_alphanumeric() || ch == '_' || ch == '-'
    });
    if provider == 0
        || !raw[index..]
            .chars()
            .next()
            .is_some_and(|ch| ch.is_ascii_alphabetic())
    {
        return None;
    }
    // `-` is a provider char, so the name may end inside the run: try the
    // longest the `{0,31}` budget allows, then backtrack like the regex.
    let mut split = None;
    for length in (1..=provider.min(32)).rev() {
        if raw[index + length..].starts_with("-session:") {
            split = Some(length);
            break;
        }
    }
    index += split? + "-session:".len();
    let session = class_run(&raw[index..], |ch| {
        ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-')
    });
    if session == 0 {
        return None;
    }
    // The session class also matches the footer's own dashes, so shorten it
    // until `\s*-->` fits (session chars are ASCII, so one byte per step).
    let mut end = index + session;
    while end > index {
        let gap = skip_space(&raw[end..]);
        if raw[end + gap..].starts_with("-->") {
            return Some(end + gap + 3);
        }
        end -= 1;
    }
    None
}

/// Python's `\s` for a `str` pattern: Unicode whitespace plus the separator
/// controls `char::is_whitespace` leaves out.
fn is_py_space(ch: char) -> bool {
    ch.is_whitespace() || matches!(ch, '\u{1c}'..='\u{1f}')
}

/// `str.strip()`: Python's `str.isspace()` takes U+001C–U+001F as whitespace,
/// `char::is_whitespace` keeps them as text.
pub(crate) fn py_strip(text: &str) -> &str {
    text.trim_matches(is_py_space)
}

/// `str.rstrip()`, for the description rstrip (`sqlite.py:224-225,2306-2313`).
pub(crate) fn py_rstrip(text: &str) -> &str {
    text.trim_end_matches(is_py_space)
}

/// Python `repr(str)` for error messages (`{name!r}`): single quotes unless the
/// text contains `'` and no `"`, with backslash/quote/control escapes.
pub(crate) fn py_repr_str(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(text.len() + 2);
    out.push(quote);
    for ch in text.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{08}' => out.push_str("\\x08"),
            '\u{0b}' => out.push_str("\\x0b"),
            '\u{0c}' => out.push_str("\\x0c"),
            other if other == quote => {
                out.push('\\');
                out.push(other);
            }
            other if (other as u32) < 0x20 || other as u32 == 0x7f => {
                out.push_str(&format!("\\x{:02x}", other as u32));
            }
            other => out.push(other),
        }
    }
    out.push(quote);
    out
}

/// Byte length of the leading run of `text` whose chars `allowed` accepts.
fn class_run(text: &str, allowed: impl Fn(char) -> bool) -> usize {
    text.char_indices()
        .find(|(_, ch)| !allowed(*ch))
        .map_or(text.len(), |(index, _)| index)
}

fn skip_space(text: &str) -> usize {
    class_run(text, is_py_space)
}

/// `BuiltinBoard.attachment_is_image` (`sqlite.py:1792-1818`): best-effort
/// inline-image check for an existing file attachment, used by report
/// attachment normalization.
pub(crate) fn attachment_is_image_by_id(
    conn: &Connection,
    attachment_id: &str,
    attachments_dir: &Path,
) -> Result<Option<bool>, DbError> {
    let aid = py_strip(attachment_id);
    if !crate::api::valid_card_id(aid) {
        return Err(DbError::Value("invalid attachment id".into()));
    }
    let row = conn
        .query_row(
            "SELECT kind, name, mime_type, storage_path FROM attachments WHERE id = ?1",
            [aid],
            |row| {
                Ok((
                    row.get::<_, Option<String>>(0)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(2)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(3)?.unwrap_or_default(),
                ))
            },
        )
        .optional()?;
    let Some((kind, name, stored, storage_path)) = row else {
        return Ok(None);
    };
    if kind != "file" {
        return Ok(None);
    }
    let stored = py_strip(&stored);
    let mime = effective_mime(&name, stored, &storage_path, attachments_dir);
    Ok(Some(is_inline_image(&mime)))
}

/// The resolved MIME type of a stored attachment id (`None` for an unknown id
/// or a link). Reports saved an upload-time guess; this re-reads the truth.
pub(crate) fn attachment_mime_by_id(
    conn: &Connection,
    attachment_id: &str,
    attachments_dir: &Path,
) -> Option<String> {
    let aid = py_strip(attachment_id);
    if !crate::api::valid_card_id(aid) {
        return None;
    }
    let (kind, name, stored, storage_path) = conn
        .query_row(
            "SELECT kind, name, mime_type, storage_path FROM attachments WHERE id = ?1",
            [aid],
            |row| {
                Ok((
                    row.get::<_, Option<String>>(0)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(2)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(3)?.unwrap_or_default(),
                ))
            },
        )
        .optional()
        .ok()??;
    (kind == "file").then(|| effective_mime(&name, &stored, &storage_path, attachments_dir))
}

/// The MIME type an attachment is served as: a specific stored type wins,
/// then the file's content, then the display name. A generic stored type
/// (older agent uploads were all `application/octet-stream`) is re-sniffed.
fn effective_mime(name: &str, stored: &str, storage_path: &str, attachments_dir: &Path) -> String {
    let stored = stored.trim();
    if !is_generic_mime(stored) {
        return stored.to_string();
    }
    let head = read_head(&attachment_path(storage_path, attachments_dir));
    sniff_content_bytes(&head, name)
        .or_else(|| guess_mime_from_name(name))
        .unwrap_or("application/octet-stream")
        .to_string()
}

fn attachment_path(storage_path: &str, attachments_dir: &Path) -> PathBuf {
    let path = PathBuf::from(storage_path);
    if path.is_absolute() {
        path
    } else {
        attachments_dir.join(path)
    }
}

/// Bytes read from a file's start for content sniffing.
const SNIFF_BYTES: usize = 1024;

fn read_head(path: &Path) -> Vec<u8> {
    let mut head = vec![0u8; SNIFF_BYTES];
    match std::fs::File::open(path).and_then(|mut file| file.read(&mut head)) {
        Ok(read) => {
            head.truncate(read);
            head
        }
        Err(_) => Vec::new(),
    }
}

/// Content sniffing beyond raster images, so an agent file named only by its
/// caption (`Public ALBs (PDF)`) still opens as what it is: PDF, video,
/// audio, HTML, SVG, then UTF-8 text (CSV/Markdown/JSON by the name's hint).
fn sniff_content_bytes(data: &[u8], name: &str) -> Option<&'static str> {
    if let Some(mime) = sniff_image_bytes(data) {
        return Some(mime);
    }
    if data.starts_with(b"%PDF-") {
        return Some("application/pdf");
    }
    if data.len() >= 12 && &data[4..8] == b"ftyp" {
        return Some(match &data[8..12] {
            b"qt  " => "video/quicktime",
            b"M4A " => "audio/mp4",
            _ => "video/mp4",
        });
    }
    if data.starts_with(b"\x1a\x45\xdf\xa3") {
        return Some("video/webm");
    }
    if data.starts_with(b"ID3") || data.starts_with(b"\xff\xfb") || data.starts_with(b"\xff\xf3") {
        return Some("audio/mpeg");
    }
    if data.len() >= 12 && &data[..4] == b"RIFF" && &data[8..12] == b"WAVE" {
        return Some("audio/wav");
    }
    if data.starts_with(b"OggS") {
        return Some("audio/ogg");
    }
    if !looks_like_text(data) {
        return None;
    }
    let text = String::from_utf8_lossy(data);
    let lead = text
        .trim_start_matches('\u{feff}')
        .trim_start()
        .to_ascii_lowercase();
    if lead.starts_with("<!doctype html") || lead.starts_with("<html") {
        return Some("text/html");
    }
    if (lead.starts_with("<svg") || lead.starts_with("<?xml")) && lead.contains("<svg") {
        return Some("image/svg+xml");
    }
    // A real extension on the name beats a generic text guess.
    if let Some(mime) = guess_mime_from_name(name) {
        return Some(mime);
    }
    let hint = name.to_ascii_lowercase();
    let has = |word: &str| {
        hint.split(|ch: char| !ch.is_ascii_alphanumeric())
            .any(|part| part == word)
    };
    Some(if has("csv") {
        "text/csv"
    } else if has("markdown") || has("md") {
        "text/markdown"
    } else if has("json") {
        "application/json"
    } else {
        "text/plain"
    })
}

/// Valid UTF-8 (a multi-byte char cut at the sniff boundary is fine) with no
/// NUL or other non-whitespace control bytes.
fn looks_like_text(data: &[u8]) -> bool {
    if data.is_empty() {
        return false;
    }
    let valid = match std::str::from_utf8(data) {
        Ok(_) => data.len(),
        Err(err) if err.error_len().is_none() => err.valid_up_to(),
        Err(_) => return false,
    };
    data[..valid]
        .iter()
        .all(|byte| *byte >= 0x20 || matches!(byte, b'\t' | b'\n' | b'\r' | 0x0c))
}

/// `sniff_image_mime` (`sqlite.py:131-154`): only the five inline-safe raster
/// formats are recognised; SVG/HTML and anything else fall through.
fn sniff_image_bytes(data: &[u8]) -> Option<&'static str> {
    if data.starts_with(b"\x89PNG\r\n\x1a\n") {
        return Some("image/png");
    }
    if data.starts_with(b"\xff\xd8\xff") {
        return Some("image/jpeg");
    }
    if data.starts_with(b"GIF87a") || data.starts_with(b"GIF89a") {
        return Some("image/gif");
    }
    if data.len() >= 12 && &data[..4] == b"RIFF" && &data[8..12] == b"WEBP" {
        return Some("image/webp");
    }
    if data.len() >= 12
        && &data[4..8] == b"ftyp"
        && (&data[8..12] == b"avif" || &data[8..12] == b"avis")
    {
        return Some("image/avif");
    }
    None
}

fn is_generic_mime(mime: &str) -> bool {
    let base = mime.to_lowercase();
    let base = base.split(';').next().unwrap_or("").trim();
    base.is_empty() || base == "application/octet-stream"
}

fn is_inline_image(mime: &str) -> bool {
    let lowered = mime.to_lowercase();
    let base = lowered.split(';').next().unwrap_or("").trim();
    INLINE_IMAGES.contains(&base)
}

/// Mirrors `BuiltinBoard._board_url` (`sqlite.py:493-498`): `public_url` is already
/// `rstrip("/")`-ed by the provider (`sqlite.py:370`).
fn board_url(public_url: &str, board_id: &str) -> String {
    let trimmed = public_url.trim_end_matches('/');
    let base = trimmed.strip_suffix("/kanban").unwrap_or(trimmed);
    if base.is_empty() {
        format!("/kanban#board={board_id}")
    } else {
        format!("{base}/kanban#board={board_id}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn session_footer_is_split_like_the_provider() {
        assert_eq!(
            split_session("body\n\n<!-- opencode-session:ses_abc-1 -->  "),
            ("body".to_string(), Some("ses_abc-1".to_string()))
        );
        assert_eq!(
            split_session("plain text  "),
            ("plain text".to_string(), None)
        );
        assert_eq!(
            split_session("body <!-- bad provider!:x -->"),
            ("body <!-- bad provider!:x -->".to_string(), None)
        );
    }

    /// `_strip_session_tags` (`sqlite.py:224-225`) and the tag `edit_card`
    /// re-attaches (`sqlite.py:2306-2313`), against the same inputs Python's
    /// `SESSION_TAG_ANYWHERE_RE` / `SESSION_TAG_RE` see.
    #[test]
    fn session_tags_strip_and_reattach_like_the_provider() {
        assert_eq!(
            strip_session_tags("body <!-- opencode-session:ses_abc -->  "),
            "body"
        );
        assert_eq!(strip_session_tags("a<!--opencode-session:ses_1-->b"), "ab");
        assert_eq!(
            strip_session_tags("two <!--a-session:x--><!--b-session:y--> tags  "),
            "two  tags"
        );
        // Not tags: a provider name must start with a letter and a session id
        // may not contain spaces.
        for text in [
            "body <!-- 1bad-session:x -->",
            "body <!-- opencode-session:bad id -->",
            "body <!-- opencode-session: -->",
            "body <!-- opencode-session:ok",
        ] {
            assert_eq!(strip_session_tags(text), text.trim_end(), "{text:?}");
        }
        assert_eq!(
            trailing_session_tag("Body\n\n<!--opencode-session:ses_abc-->"),
            Some((
                "Body".to_string(),
                "<!--opencode-session:ses_abc-->".to_string(),
                "ses_abc".to_string(),
            ))
        );
        // `-` belongs to the session class too, so the regex backtracks to
        // leave the closing `-->` for the pattern.
        assert_eq!(
            trailing_session_tag("<!--x-session:ses-->"),
            Some((
                String::new(),
                "<!--x-session:ses-->".to_string(),
                "ses".to_string(),
            ))
        );
        assert_eq!(trailing_session_tag("body <!--x-session:ses--> tail"), None);
    }

    #[test]
    fn python_strip_treats_the_separator_controls_as_whitespace() {
        // `str.isspace()` takes U+001C–U+001F; `char::is_whitespace` does not.
        for sep in ['\u{1c}', '\u{1d}', '\u{1e}', '\u{1f}'] {
            assert_eq!(py_strip(&format!("{sep}body{sep}")), "body", "{sep:?}");
            assert_eq!(py_rstrip(&format!("body{sep}")), "body", "{sep:?}");
        }
        // Not whitespace to Python either, so it stays part of the text.
        assert_eq!(py_strip("\u{1b}body"), "\u{1b}body");
        assert_eq!(strip_session_tags("body\u{1c}"), "body");
        assert_eq!(
            split_session("body\u{1c}\n\n<!--x-session:ses_1-->\u{1c}"),
            ("body".to_string(), Some("ses_1".to_string()))
        );
    }

    #[test]
    fn board_url_matches_provider_shape() {
        assert_eq!(board_url("", "b1"), "/kanban#board=b1");
        assert_eq!(
            board_url("http://localhost:8787", "b1"),
            "http://localhost:8787/kanban#board=b1"
        );
        assert_eq!(
            board_url("http://localhost:8787/kanban", "b1"),
            "http://localhost:8787/kanban#board=b1"
        );
        // The provider rstrip("/")s `public_url`, so trailing slashes never double up.
        assert_eq!(
            board_url("http://localhost:8787/", "b1"),
            "http://localhost:8787/kanban#board=b1"
        );
        assert_eq!(board_url("/", "b1"), "/kanban#board=b1");
    }

    #[test]
    fn comment_ids_and_timestamps_use_the_provider_format() {
        let first = new_id();
        let second = new_id();
        assert_eq!(first.len(), 19, "19-digit numeric id");
        assert!(first.chars().all(|c| c.is_ascii_digit()));
        assert!(second > first, "ids must increase monotonically");

        let now = now_iso();
        assert_eq!(now.len(), 20, "seconds precision plus Z: {now}");
        assert!(now.ends_with('Z'), "{now}");
        assert_eq!(now.as_bytes()[10], b'T', "{now}");
    }

    #[test]
    fn civil_from_days_matches_known_dates() {
        assert_eq!(civil_from_days(0), (1970, 1, 1));
        assert_eq!(civil_from_days(19_723), (2024, 1, 1));
        assert_eq!(civil_from_days(11_016), (2000, 2, 29));
        assert_eq!(civil_from_days(20_801), (2026, 12, 14));
    }

    /// `kanban._sanitize_filename`; every expected value is what Python produced
    /// for the same input.
    #[test]
    fn filenames_sanitize_like_kanban() {
        for (raw, expected) in [
            ("../../Badge.PNG", "Badge.PNG"),
            ("dir\\sub\\pic.png", "pic.png"),
            ("a\u{1}b\u{7f}.txt", "ab.txt"),
            ("report...", "report"),
            ("../", "attachment"),
            ("\u{fffd}.png", "\u{fffd}.png"),
            ("  spaced.txt  ", "spaced.txt"),
            ("clipboard", "clipboard"),
            ("", "attachment"),
            (".", "attachment"),
            ("a.b/c", "c"),
        ] {
            assert_eq!(sanitize_filename(raw), expected, "{raw:?}");
        }
        assert_eq!(
            sanitize_filename(&format!("{}.png", "a".repeat(200))),
            format!("{}.png", "a".repeat(116))
        );
        // The 16-character extension cap counts its leading dot.
        assert_eq!(
            sanitize_filename(&format!("file.{}", "x".repeat(20))),
            format!("file.{}", "x".repeat(15))
        );
    }

    /// `_resolve_attachment_mime` with `stored = ""`: the source suffix, then the
    /// magic bytes, then the display name (`sqlite.py:173-203`).
    #[test]
    fn attachment_mime_uses_suffix_then_magic_then_name() {
        assert_eq!(
            resolve_attachment_mime("pic.png", "pic.png", b"\xff\xd8\xff"),
            "image/png"
        );
        assert_eq!(resolve_attachment_mime("X.PNG", "X.PNG", b""), "image/png");
        assert_eq!(
            resolve_attachment_mime("blob.bin", "blob.bin", b"\x89PNG\r\n\x1a\n"),
            "image/png"
        );
        assert_eq!(
            resolve_attachment_mime("blob", "pic.webp", b"nope"),
            "image/webp"
        );
        assert_eq!(
            resolve_attachment_mime("blob", "blob", b"nope"),
            "text/plain"
        );
        assert_eq!(
            resolve_attachment_mime("blob", "blob", b"\0\x01\x02"),
            "application/octet-stream"
        );
        assert_eq!(
            resolve_attachment_mime("x.tar.gz", "x.tar.gz", b""),
            "application/x-tar"
        );
        assert_eq!(
            resolve_attachment_mime("x.tgz", "x.tgz", b""),
            "application/x-tar"
        );
        assert_eq!(
            resolve_attachment_mime("x.unknownext", "x.unknownext", b""),
            "application/octet-stream"
        );
    }

    /// `kanban.upload_attachment` appends `guess_extension`'s suffix only when
    /// the `Content-Type` is a real (non-generic) type.
    #[test]
    fn extensionless_names_take_the_content_type_suffix() {
        assert_eq!(upload_name("clipboard", "image/png"), "clipboard.png");
        assert_eq!(upload_name("clipboard", "IMAGE/JPEG; q=1"), "clipboard.jpg");
        assert_eq!(
            upload_name("clipboard", "application/octet-stream"),
            "clipboard"
        );
        assert_eq!(upload_name("clipboard", ""), "clipboard");
        assert_eq!(
            upload_name("clipboard", "application/x-unknown"),
            "clipboard"
        );
        assert_eq!(upload_name("pic.png", "image/jpeg"), "pic.png");
        // The suffix survives, then sanitization caps the whole name.
        assert_eq!(upload_name("report", "text/plain"), "report.txt");
    }

    /// Minimal `attachments` table plus the temp dir the relative
    /// `storage_path` values resolve under.
    fn attachment_store() -> (Connection, tempfile::TempDir) {
        let dir = tempfile::tempdir().unwrap();
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE attachments (
                id TEXT PRIMARY KEY,
                card_id TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'file',
                url TEXT NOT NULL DEFAULT '',
                mime_type TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                storage_path TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT ''
            );",
        )
        .unwrap();
        (conn, dir)
    }

    fn insert_attachment_row(
        conn: &Connection,
        id: &str,
        name: &str,
        kind: &str,
        mime_type: &str,
        size_bytes: i64,
        storage_path: &str,
    ) {
        conn.execute(
            "INSERT INTO attachments (id, name, kind, mime_type, size_bytes, storage_path) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            rusqlite::params![id, name, kind, mime_type, size_bytes, storage_path],
        )
        .unwrap();
    }

    const PNG: &[u8] = b"\x89PNG\r\n\x1a\nrest-of-the-bytes";

    #[test]
    fn attachment_bytes_rejects_ids_outside_the_pattern() {
        let (conn, dir) = attachment_store();
        for bad in ["../x", "", "a/b", "id with space"] {
            assert!(
                matches!(
                    attachment_bytes(&conn, bad, 1024, dir.path()),
                    Err(DbError::Value(message)) if message == "invalid attachment id"
                ),
                "{bad:?}"
            );
        }
    }

    #[test]
    fn attachment_bytes_strips_the_id_and_resolves_a_relative_path() {
        let (conn, dir) = attachment_store();
        std::fs::write(dir.path().join("stored"), PNG).unwrap();
        insert_attachment_row(&conn, "a1", "", "file", "image/png", 0, "stored");
        let (data, mime, filename) = attachment_bytes(&conn, " a1\t", 1024, dir.path())
            .unwrap()
            .unwrap();
        assert_eq!(data, PNG);
        assert_eq!(mime, "image/png");
        // An empty name falls back to the id.
        assert_eq!(filename, "a1");
    }

    #[test]
    fn attachment_bytes_prefers_a_stored_mime_type() {
        let (conn, dir) = attachment_store();
        std::fs::write(dir.path().join("stored"), b"a,b\n").unwrap();
        insert_attachment_row(&conn, "a1", "pic.png", "file", "text/csv", 0, "stored");
        assert_eq!(
            attachment_bytes(&conn, "a1", 1024, dir.path()).unwrap(),
            Some((
                b"a,b\n".to_vec(),
                "text/csv".to_string(),
                "pic.png".to_string()
            ))
        );
    }

    #[test]
    fn sniff_content_recognizes_documents_media_and_text() {
        assert_eq!(
            sniff_content_bytes(b"%PDF-1.7\n", "Report (PDF)"),
            Some("application/pdf")
        );
        assert_eq!(
            sniff_content_bytes(b"\0\0\0\x18ftypisom", "clip"),
            Some("video/mp4")
        );
        assert_eq!(
            sniff_content_bytes(b"\x1a\x45\xdf\xa3\x01", "clip"),
            Some("video/webm")
        );
        assert_eq!(
            sniff_content_bytes(b"<!DOCTYPE html><p>", "page"),
            Some("text/html")
        );
        assert_eq!(
            sniff_content_bytes(b"<svg xmlns=", "chart"),
            Some("image/svg+xml")
        );
        assert_eq!(
            sniff_content_bytes(b"a,b\n1,2\n", "ALB map (CSV)"),
            Some("text/csv")
        );
        assert_eq!(
            sniff_content_bytes(b"# Title\n", "LBs (Markdown)"),
            Some("text/markdown")
        );
        assert_eq!(
            sniff_content_bytes(b"plain words", "notes"),
            Some("text/plain")
        );
        assert_eq!(sniff_content_bytes(b"\0\x01\x02binary", "blob"), None);
        // A multi-byte char cut at the sniff boundary is still text.
        let cut = "\u{3042}".as_bytes();
        assert!(looks_like_text(&[b"ok ".as_slice(), &cut[..2]].concat()));
    }

    #[test]
    fn attachment_bytes_prefers_magic_bytes_over_the_name_suffix() {
        let (conn, dir) = attachment_store();
        std::fs::write(dir.path().join("one"), b"a,b\n").unwrap();
        insert_attachment_row(&conn, "a1", "notes.csv", "file", "", 0, "one");
        assert_eq!(
            attachment_bytes(&conn, "a1", 1024, dir.path())
                .unwrap()
                .unwrap()
                .1,
            "text/csv"
        );
        // `application/octet-stream` carries no information either.
        insert_attachment_row(
            &conn,
            "a2",
            "notes.csv",
            "file",
            "application/octet-stream",
            0,
            "one",
        );
        assert_eq!(
            attachment_bytes(&conn, "a2", 1024, dir.path())
                .unwrap()
                .unwrap()
                .1,
            "text/csv"
        );
        // Bytes win over a misleading suffix: Python passes no path on reads.
        std::fs::write(dir.path().join("png"), PNG).unwrap();
        insert_attachment_row(&conn, "a3", "photo.txt", "file", "", 0, "png");
        assert_eq!(
            attachment_bytes(&conn, "a3", 1024, dir.path())
                .unwrap()
                .unwrap()
                .1,
            "image/png"
        );
        // A name with no suffix also falls through to the header bytes.
        insert_attachment_row(
            &conn,
            "a4",
            "clipboard",
            "file",
            "",
            PNG.len() as i64,
            "png",
        );
        assert_eq!(
            attachment_bytes(&conn, "a4", 1024, dir.path())
                .unwrap()
                .unwrap()
                .1,
            "image/png"
        );
        // Nothing to go on: the generic default.
        std::fs::write(dir.path().join("three"), b"\x00\x01").unwrap();
        insert_attachment_row(&conn, "a5", "clipboard", "file", "", 0, "three");
        assert_eq!(
            attachment_bytes(&conn, "a5", 1024, dir.path())
                .unwrap()
                .unwrap()
                .1,
            "application/octet-stream"
        );
    }

    #[test]
    fn attachment_bytes_returns_none_for_unknown_link_or_missing_file() {
        let (conn, dir) = attachment_store();
        assert_eq!(
            attachment_bytes(&conn, "nope", 1024, dir.path()).unwrap(),
            None
        );
        insert_attachment_row(&conn, "a1", "x", "link", "", 0, "");
        assert_eq!(
            attachment_bytes(&conn, "a1", 1024, dir.path()).unwrap(),
            None
        );
        insert_attachment_row(&conn, "a2", "x", "file", "", 0, "missing");
        assert_eq!(
            attachment_bytes(&conn, "a2", 1024, dir.path()).unwrap(),
            None
        );
        // An empty storage path joins to the directory, which cannot be read.
        insert_attachment_row(&conn, "a3", "x", "file", "", 0, "");
        assert_eq!(
            attachment_bytes(&conn, "a3", 1024, dir.path()).unwrap(),
            None
        );
    }

    #[test]
    fn attachment_bytes_enforces_the_cap_before_and_after_reading() {
        let (conn, dir) = attachment_store();
        std::fs::write(dir.path().join("stored"), PNG).unwrap();
        // The row's size is checked before the filesystem is touched.
        insert_attachment_row(&conn, "a1", "x", "file", "", 4096, "missing");
        // The real bytes are checked when the row lies.
        insert_attachment_row(&conn, "a2", "x", "file", "", 0, "stored");
        for id in ["a1", "a2"] {
            assert!(
                matches!(
                    attachment_bytes(&conn, id, 8, dir.path()),
                    Err(DbError::Value(message))
                        if message == "attachment exceeds the maximum allowed size"
                ),
                "{id}"
            );
        }
        assert!(
            attachment_bytes(&conn, "a2", PNG.len() as i64, dir.path())
                .unwrap()
                .is_some()
        );
    }

    fn delete_schema() -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "PRAGMA foreign_keys=ON;
             CREATE TABLE boards (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, position REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             CREATE TABLE lists (
                id TEXT PRIMARY KEY, board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
                name TEXT NOT NULL, type TEXT NOT NULL DEFAULT 'active',
                position REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             CREATE TABLE cards (
                id TEXT PRIMARY KEY,
                board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
                list_id TEXT NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
                title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                position REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             CREATE TABLE labels (
                id TEXT PRIMARY KEY,
                board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
                title TEXT NOT NULL, color TEXT NOT NULL DEFAULT '',
                position REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             CREATE TABLE card_labels (
                card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                label_id TEXT NOT NULL REFERENCES labels(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL, PRIMARY KEY (card_id, label_id)
             );
             CREATE TABLE comments (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
                card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                body_text TEXT NOT NULL DEFAULT '', body_raw TEXT NOT NULL DEFAULT '',
                author_kind TEXT NOT NULL DEFAULT 'bot', author_username TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             CREATE TABLE checklists (
                id TEXT PRIMARY KEY,
                card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                name TEXT NOT NULL, position REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             CREATE TABLE checklist_items (
                id TEXT PRIMARY KEY,
                checklist_id TEXT NOT NULL REFERENCES checklists(id) ON DELETE CASCADE,
                text TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0,
                position REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             CREATE TABLE attachments (
                id TEXT PRIMARY KEY,
                card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                name TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'file',
                url TEXT NOT NULL DEFAULT '', mime_type TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0, storage_path TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
             );
             CREATE TABLE card_links (
                blocker_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                blocked_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL, PRIMARY KEY (blocker_id, blocked_id)
             );
             INSERT INTO boards VALUES ('b1', 'General', 0, 'now', 'now');
             INSERT INTO lists VALUES ('l1', 'b1', 'To-Do', 'active', 0, 'now', 'now');
             INSERT INTO cards VALUES ('c1', 'b1', 'l1', 'one', '', 0, 'now', 'now');
             INSERT INTO cards VALUES ('c2', 'b1', 'l1', 'two', '', 1, 'now', 'now');
             INSERT INTO labels VALUES ('lab1', 'b1', 'x', '', 0, 'now', 'now');
             INSERT INTO card_labels VALUES ('c1', 'lab1', 'now'), ('c2', 'lab1', 'now');
             INSERT INTO comments (id, card_id, created_at, updated_at) VALUES ('m1', 'c1', 'now', 'now');
             INSERT INTO comments (id, card_id, created_at, updated_at) VALUES ('m2', 'c2', 'now', 'now');
             INSERT INTO checklists VALUES ('cl1', 'c1', 'list', 0, 'now', 'now');
             INSERT INTO checklist_items VALUES ('ci1', 'cl1', 'item', 0, 0, 'now', 'now');
             INSERT INTO attachments (id, card_id, storage_path, created_at)
                VALUES ('a1', 'c1', 'ab/one', 'now'), ('a2', 'c2', 'cd/two', 'now');
             INSERT INTO card_links VALUES ('c1', 'c2', 'now');",
        )
        .unwrap();
        conn
    }

    #[test]
    fn delete_card_cascades_and_unlinks_after_commit() {
        let dir = tempfile::tempdir().unwrap();
        let attachments = dir.path().join("attachments");
        std::fs::create_dir_all(attachments.join("ab")).unwrap();
        std::fs::create_dir_all(attachments.join("cd")).unwrap();
        let one = attachments.join("ab/one");
        let two = attachments.join("cd/two");
        std::fs::write(&one, b"one").unwrap();
        std::fs::write(&two, b"two").unwrap();
        let conn = delete_schema();

        assert!(delete_card(&conn, " c1 ", &attachments).unwrap());
        assert!(!one.exists());
        assert!(!attachments.join("ab").exists());
        assert!(two.exists(), "another card's attachment stays");
        let count = |table: &str, clause: &str| -> i64 {
            conn.query_row(
                &format!("SELECT COUNT(*) FROM {table} WHERE {clause}"),
                [],
                |row| row.get(0),
            )
            .unwrap()
        };
        assert_eq!(count("cards", "id = 'c1'"), 0);
        assert_eq!(count("cards", "id = 'c2'"), 1);
        assert_eq!(count("card_labels", "card_id = 'c1'"), 0);
        assert_eq!(count("card_labels", "card_id = 'c2'"), 1);
        assert_eq!(count("comments", "card_id = 'c1'"), 0);
        assert_eq!(count("comments", "card_id = 'c2'"), 1);
        assert_eq!(count("checklists", "card_id = 'c1'"), 0);
        assert_eq!(count("checklist_items", "checklist_id = 'cl1'"), 0);
        assert_eq!(count("attachments", "card_id = 'c1'"), 0);
        assert_eq!(count("attachments", "card_id = 'c2'"), 1);
        assert_eq!(
            count("card_links", "blocker_id = 'c1' OR blocked_id = 'c1'"),
            0
        );
    }

    #[test]
    fn delete_card_missing_returns_false_without_touching_files() {
        let dir = tempfile::tempdir().unwrap();
        let attachments = dir.path().join("attachments");
        std::fs::create_dir_all(&attachments).unwrap();
        let file = attachments.join("keep");
        std::fs::write(&file, b"keep").unwrap();
        let conn = delete_schema();
        assert!(!delete_card(&conn, "missing", &attachments).unwrap());
        assert!(file.exists());
        assert!(matches!(
            delete_card(&conn, "   ", &attachments),
            Err(DbError::Value(message)) if message == "invalid card id"
        ));
        assert!(
            conn.execute("DELETE FROM cards WHERE id = 'nope'", [])
                .unwrap()
                == 0
        );
    }

    #[test]
    fn unlink_attachment_file_refuses_outside_and_cleans_prefix_dir() {
        let dir = tempfile::tempdir().unwrap();
        let attachments = dir.path().join("attachments");
        std::fs::create_dir_all(attachments.join("ab")).unwrap();
        std::fs::write(attachments.join("ab/one"), b"one").unwrap();
        // Relative storage path removes the file and its now-empty prefix dir.
        unlink_attachment_file("ab/one", &attachments);
        assert!(!attachments.join("ab/one").exists());
        assert!(!attachments.join("ab").exists());

        // Absolute path inside the store is allowed.
        std::fs::create_dir_all(attachments.join("cd")).unwrap();
        let inside = attachments.join("cd/two");
        std::fs::write(&inside, b"two").unwrap();
        unlink_attachment_file(&inside.to_string_lossy(), &attachments);
        assert!(!inside.exists());
        assert!(!attachments.join("cd").exists());

        // Missing file and empty/non-empty prefix dir are harmless no-ops.
        std::fs::create_dir_all(attachments.join("ef")).unwrap();
        std::fs::write(attachments.join("ef/sibling"), b"s").unwrap();
        unlink_attachment_file("ef/missing", &attachments);
        assert!(attachments.join("ef/sibling").exists());
        unlink_attachment_file("", &attachments);
        unlink_attachment_file("   ", &attachments);

        // Base itself is never removed.
        unlink_attachment_file(".", &attachments);
        unlink_attachment_file(&attachments.to_string_lossy(), &attachments);
        assert!(attachments.is_dir());

        // Outside paths, relative and absolute, stay untouched.
        let outside = dir.path().join("outside.txt");
        std::fs::write(&outside, b"outside").unwrap();
        unlink_attachment_file("../outside.txt", &attachments);
        unlink_attachment_file(&outside.to_string_lossy(), &attachments);
        assert!(outside.exists());

        // A symlink pointing outside resolves outside and is refused.
        #[cfg(unix)]
        {
            use std::os::unix::fs::symlink;
            let link = attachments.join("escape");
            symlink(&outside, &link).unwrap();
            unlink_attachment_file("escape", &attachments);
            assert!(outside.exists());
            assert!(link.symlink_metadata().is_ok());
            let existing_dir = attachments.join("existing");
            std::fs::create_dir_all(&existing_dir).unwrap();
            symlink(&outside, existing_dir.join("link")).unwrap();
            unlink_attachment_file("existing/link", &attachments);
            assert!(outside.exists());
        }
    }

    #[test]
    fn create_board_inserts_board_columns_and_seed_labels_in_one_shape() {
        let conn = delete_schema();
        let columns = [
            "Backlog",
            "To-Do",
            "Queue",
            "Need Action",
            "Planning",
            "Doing",
            "Done",
        ];
        let board = create_board(
            &conn,
            "ideas",
            &columns,
            "ai",
            "http://localhost:8787/kanban",
        )
        .unwrap();
        assert_eq!(board.name, "ideas");
        assert_eq!(board.id.len(), 19);
        assert_eq!(
            board.url,
            format!("http://localhost:8787/kanban#board={}", board.id)
        );
        assert_eq!(board.columns, columns);
        assert_eq!(board.card_count, 0);

        let (position, name, created_at, updated_at): (f64, String, String, String) = conn
            .query_row(
                "SELECT position, name, created_at, updated_at FROM boards WHERE id = ?1",
                [&board.id],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .unwrap();
        assert_eq!(position, 65536.0);
        assert_eq!(name, "ideas");
        assert_eq!(created_at, updated_at);
        assert_eq!(created_at.len(), 20);
        assert!(created_at.ends_with('Z'));

        let lists: Vec<(String, String, f64)> = conn
            .prepare("SELECT name, type, position FROM lists WHERE board_id = ?1 ORDER BY position")
            .unwrap()
            .query_map([&board.id], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?))
            })
            .unwrap()
            .collect::<Result<_, _>>()
            .unwrap();
        assert_eq!(lists.len(), columns.len());
        assert_eq!(
            lists[0],
            ("Backlog".to_string(), "active".to_string(), 65536.0)
        );
        assert_eq!(
            lists[6],
            ("Done".to_string(), "closed".to_string(), 7.0 * 65536.0)
        );

        let labels: Vec<(String, String, String, f64)> = conn
            .prepare(
                "SELECT id, title, color, position FROM labels \
                 WHERE board_id = ?1 ORDER BY position",
            )
            .unwrap()
            .query_map([&board.id], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
            })
            .unwrap()
            .collect::<Result<_, _>>()
            .unwrap();
        assert_eq!(labels.len(), 1);
        assert_eq!(labels[0].1, "ai");
        assert_eq!(labels[0].2, "4f7cff");
        assert_eq!(labels[0].3, 65536.0);
        assert_eq!(labels[0].0.len(), 19);

        assert!(matches!(
            create_board(&conn, "  ", &columns, "ai", ""),
            Err(DbError::Value(message)) if message == "board name is required"
        ));
        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM boards", [], |row| row.get(0))
            .unwrap();
        assert_eq!(count, 2);
    }
}
