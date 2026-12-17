//! Version-string composition shared by `build.rs` and the runtime.
//!
//! Mirrors `version.py`: the repo `VERSION` file is the semver base, and git
//! build metadata (`+build.<count>.<short-sha>[.dirty]`) is appended at build
//! time. `build.rs` includes `utils/version_format.rs` with `#[path]`, so it must stay free of
//! dependencies and of `std::process` (the binary never spawns git).

/// Value used when the `VERSION` file is missing, unreadable, or malformed.
pub const FALLBACK: &str = "0.0.0";

/// Return `true` when `value` looks like a semver base (permissive check).
///
/// Matches `version.py::_SEMVER_RE`: a three-part numeric core, an optional
/// `-<pre-release>` and an optional single `+<metadata>` suffix, each made of
/// ASCII alphanumerics, `.` and `-` (so a trailing or doubled separator fails).
pub fn is_valid_version(value: &str) -> bool {
    let (core_and_pre, build) = match value.split_once('+') {
        Some((head, build)) => (head, Some(build)),
        None => (value, None),
    };
    if !build.is_none_or(is_identifier) {
        return false;
    }
    let core = match core_and_pre.split_once('-') {
        Some((core, pre)) => {
            if !is_identifier(pre) {
                return false;
            }
            core
        }
        None => core_and_pre,
    };
    let parts: Vec<&str> = core.split('.').collect();
    parts.len() == 3
        && parts
            .iter()
            .all(|part| !part.is_empty() && part.bytes().all(|byte| byte.is_ascii_digit()))
}

/// Non-empty ASCII alphanumeric/`.`/`-` run: rejects a second `+` and empty
/// suffixes such as a trailing `-` or `+`.
fn is_identifier(value: &str) -> bool {
    !value.is_empty()
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'-'))
}

/// `off`/`0`/`false`/`no` (case-insensitive, trimmed) request the bare base.
pub fn metadata_enabled(value: Option<&str>) -> bool {
    !matches!(
        value
            .unwrap_or_default()
            .trim()
            .to_ascii_lowercase()
            .as_str(),
        "off" | "0" | "false" | "no"
    )
}

/// Return `value` without its `+build…` metadata (the `.dirty` marker included).
pub fn strip_build_metadata(value: &str) -> &str {
    value.trim().split('+').next().unwrap_or_default()
}

/// Return `base` with git build metadata appended.
///
/// Any metadata already in `base` is replaced (never duplicated) while a
/// pre-release suffix is preserved. A disabled build, or a missing count/SHA,
/// yields the bare base (`version.py::compose_version`).
pub fn compose_version(
    base: &str,
    count: Option<u32>,
    sha: Option<&str>,
    dirty: bool,
    enabled: bool,
) -> String {
    let (Some(count), Some(sha)) = (count, sha) else {
        return base.to_string();
    };
    if !enabled || sha.is_empty() {
        return base.to_string();
    }
    let clean_base = base.split('+').next().unwrap_or(base);
    let version = format!("{clean_base}+build.{count}.{sha}");
    if dirty {
        format!("{version}.dirty")
    } else {
        version
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compose_appends_build_metadata_and_dirty_marker() {
        assert_eq!(
            compose_version("1.0.0", Some(42), Some("a1b2c3d"), false, true),
            "1.0.0+build.42.a1b2c3d"
        );
        assert_eq!(
            compose_version("1.0.0", Some(42), Some("a1b2c3d"), true, true),
            "1.0.0+build.42.a1b2c3d.dirty"
        );
    }

    #[test]
    fn compose_returns_bare_base_when_disabled_or_unknown() {
        assert_eq!(
            compose_version("1.0.0", Some(42), Some("a1b2c3d"), true, false),
            "1.0.0"
        );
        assert_eq!(
            compose_version("1.0.0", None, Some("a1b2c3d"), true, true),
            "1.0.0"
        );
        assert_eq!(
            compose_version("1.0.0", Some(42), None, true, true),
            "1.0.0"
        );
    }

    #[test]
    fn compose_replaces_existing_metadata_and_keeps_prerelease() {
        assert_eq!(
            compose_version(
                "2.0.0-rc.1+build.9.oldsha",
                Some(5),
                Some("abc1234"),
                false,
                true
            ),
            "2.0.0-rc.1+build.5.abc1234"
        );
    }

    #[test]
    fn valid_version_accepts_semver_and_rejects_noise() {
        assert!(is_valid_version("1.0.0"));
        assert!(is_valid_version("1.2.3-rc.1+build.5"));
        assert!(!is_valid_version("1.0"));
        assert!(!is_valid_version("1.0.0\n"));
        assert!(!is_valid_version(""));
        assert!(!is_valid_version("v1.0.0"));
        assert!(!is_valid_version("1.0.0-"));
        assert!(!is_valid_version("1.0.0+"));
        assert!(!is_valid_version("1.0.0+build.1+2"));
        assert!(!is_valid_version("1.0.-rc"));
        assert!(!is_valid_version("1..0"));
    }

    #[test]
    fn strip_build_metadata_returns_the_bare_base() {
        assert_eq!(strip_build_metadata("1.0.0"), "1.0.0");
        assert_eq!(strip_build_metadata("1.0.0+build.5.abc1234"), "1.0.0");
        assert_eq!(
            strip_build_metadata("1.2.3-rc.1+build.5.abc1234.dirty"),
            "1.2.3-rc.1"
        );
        assert_eq!(strip_build_metadata(" 1.0.0+build.1.x "), "1.0.0");
    }

    #[test]
    fn metadata_enabled_matches_version_py() {
        for value in [None, Some(""), Some("on"), Some("1")] {
            assert!(metadata_enabled(value), "{value:?}");
        }
        for value in [
            Some("off"),
            Some("0"),
            Some("false"),
            Some("NO"),
            Some(" off "),
        ] {
            assert!(!metadata_enabled(value), "{value:?}");
        }
    }
}
