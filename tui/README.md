# kb-agent-tui

Read-only, live terminal view of the Planka board used by the kb-agent.

- Columns, cards, labels, and the `●` marker for cards with an agent session
- Selected card's `Subagents & Tasks` checklists with progress
- Polls Planka every 3 seconds (`r` to refresh now)

It reads `[secrets] planka_api_key` and `[board] trigger_label` from
`~/.config/kb-agent/config.toml` (honoring `KB_CONFIG_FILE`), deriving the
Planka URL from `[runtime] public_url` + `/board` (or `[derived] planka_url`).
Legacy `~/.config/kb-agent/env` values are used as a fallback. It picks the
board named after the trigger label (falling back to `Agy`).

## Usage

```bash
cd ~/workspace/kb-agent/tui
cargo run --release
```

| Key | Action |
| --- | --- |
| `Tab` / `Shift+Tab` | Next / previous column |
| `↑` / `↓` or `k` / `j` | Move between cards |
| `o` | Open selected card in the browser (`xdg-open`) |
| `r` | Refresh now |
| `q` / `Esc` | Quit |
