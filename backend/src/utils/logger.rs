//! Tracing subscriber setup for `belphegord`.

/// Install the process-wide tracing subscriber at `INFO` level.
pub fn init() {
    tracing_subscriber::fmt()
        .with_max_level(tracing::Level::INFO)
        .init();
}
