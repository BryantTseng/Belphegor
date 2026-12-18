//! Stateless Streamable HTTP MCP endpoint (`POST /mcp`): JSON-RPC 2.0 over a
//! single JSON response, exposing the existing board API handlers as tools.

use std::future::Future;

use axum::body::Body;
use axum::extract::{RawQuery, Request, State};
use axum::http::{Method, StatusCode, header};
use axum::response::{IntoResponse, Response};
use serde_json::{Map, Value, json};

use crate::api::AppState;

const PROTOCOL_VERSIONS: [&str; 2] = ["2025-06-18", "2025-03-26"];
const DEFAULT_PROTOCOL_VERSION: &str = "2025-06-18";
const MAX_BODY_BYTES: usize = 1024 * 1024;

pub async fn mcp_route(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return Response::builder()
            .status(StatusCode::METHOD_NOT_ALLOWED)
            .header(header::ALLOW, "POST")
            .header(header::CONTENT_TYPE, "application/json")
            .body(Body::from(r#"{"error":"method not allowed"}"#))
            .unwrap_or_else(|_| StatusCode::METHOD_NOT_ALLOWED.into_response());
    }
    if crate::api::cross_origin_write(request.headers()) {
        return crate::api::ApiError::forbidden("cross-origin writes are not allowed")
            .into_response();
    }
    let bytes = match axum::body::to_bytes(request.into_body(), MAX_BODY_BYTES).await {
        Ok(bytes) => bytes,
        Err(_) => {
            return json_response(rpc_error(
                Value::Null,
                -32700,
                "Parse error: body too large or unreadable",
            ));
        }
    };
    let value: Value = match serde_json::from_slice(&bytes) {
        Ok(value) => value,
        Err(_) => return json_response(rpc_error(Value::Null, -32700, "Parse error")),
    };
    if value.is_array() {
        return json_response(rpc_error(
            Value::Null,
            -32600,
            "Invalid Request: batch requests are not supported",
        ));
    }
    let Some(object) = value.as_object() else {
        return json_response(rpc_error(Value::Null, -32600, "Invalid Request"));
    };
    let id_present = object.contains_key("id");
    let id = match object.get("id") {
        None => Value::Null,
        Some(value @ (Value::String(_) | Value::Number(_) | Value::Null)) => value.clone(),
        Some(_) => {
            return json_response(rpc_error(
                Value::Null,
                -32600,
                "Invalid Request: invalid id",
            ));
        }
    };
    if object.get("jsonrpc").and_then(Value::as_str) != Some("2.0") {
        return json_response(rpc_error(
            id,
            -32600,
            "Invalid Request: jsonrpc must be \"2.0\"",
        ));
    }
    let Some(method) = object.get("method").and_then(Value::as_str) else {
        return json_response(rpc_error(
            id,
            -32600,
            "Invalid Request: method must be a string",
        ));
    };
    // Any valid JSON-RPC notification (no `id`) is acknowledged with an empty 202.
    if !id_present {
        return StatusCode::ACCEPTED.into_response();
    }
    let params = object.get("params");
    let result = match method {
        "initialize" => Ok(initialize_result(&state, params)),
        "ping" => Ok(json!({})),
        "notifications/initialized" => Ok(json!({})),
        "tools/list" => Ok(json!({ "tools": tools() })),
        "tools/call" => call_tool(&state, params).await,
        _ => Err((-32601, format!("Method not found: {method}"))),
    };
    match result {
        Ok(result) => json_response(json!({ "jsonrpc": "2.0", "id": id, "result": result })),
        Err((code, message)) => json_response(rpc_error(id, code, message)),
    }
}

fn initialize_result(state: &AppState, params: Option<&Value>) -> Value {
    let requested = params
        .and_then(Value::as_object)
        .and_then(|params| params.get("protocolVersion"))
        .and_then(Value::as_str);
    let protocol_version = requested
        .filter(|version| PROTOCOL_VERSIONS.contains(version))
        .unwrap_or(DEFAULT_PROTOCOL_VERSION);
    json!({
        "protocolVersion": protocol_version,
        "capabilities": { "tools": { "listChanged": false } },
        "serverInfo": { "name": "belphegor", "version": state.version.to_string() },
    })
}

async fn call_tool(state: &AppState, params: Option<&Value>) -> Result<Value, (i32, String)> {
    let Some(params) = params.and_then(Value::as_object) else {
        return Err((-32602, "Invalid params: expected an object".to_string()));
    };
    let Some(name) = params.get("name").and_then(Value::as_str) else {
        return Err((-32602, "Invalid params: name must be a string".to_string()));
    };
    let empty = Map::new();
    let arguments = match params.get("arguments") {
        None | Some(Value::Null) => &empty,
        Some(Value::Object(arguments)) => arguments,
        Some(_) => {
            return Err((
                -32602,
                "Invalid params: arguments must be an object".to_string(),
            ));
        }
    };
    if !tools().iter().any(|tool| tool["name"] == name) {
        return Err((-32602, format!("Unknown tool: {name}")));
    }
    invoke(state, name, arguments)
        .await
        .map_err(|message| (-32602, format!("Invalid params: {message}")))
}

/// Dispatch a tool to the existing API handler. Keeping the calls in-process
/// preserves the handlers' validation, status codes and side effects verbatim.
async fn invoke(state: &AppState, name: &str, args: &Map<String, Value>) -> Result<Value, String> {
    let response = match name {
        "list_boards" => crate::api::boards(State(state.clone()))
            .await
            .into_response(),
        "get_board" => {
            let board_id = required_string(args, "board_id")?;
            let query = format!("board_id={}", percent_encode(&board_id));
            crate::api::board(State(state.clone()), RawQuery(Some(query)))
                .await
                .into_response()
        }
        "get_card" => {
            let card_id = required_string(args, "card_id")?;
            let query = format!("card_id={}", percent_encode(&card_id));
            crate::api::card(State(state.clone()), RawQuery(Some(query)))
                .await
                .into_response()
        }
        "create_card" => {
            let mut body = Map::new();
            body.insert("board_id".into(), json!(required_string(args, "board_id")?));
            body.insert("list_id".into(), json!(required_string(args, "list_id")?));
            body.insert("title".into(), json!(required_string(args, "title")?));
            if let Some(description) = optional_string(args, "description")? {
                body.insert("description".into(), json!(description));
            }
            if let Some(labels) = args.get("labels") {
                let Value::Array(items) = labels else {
                    return Err("labels must be an array of strings".to_string());
                };
                if !items.iter().all(Value::is_string) {
                    return Err("labels must be an array of strings".to_string());
                }
                body.insert("labels".into(), json!(items));
            }
            if let Some(blocked_by) = args.get("blocked_by") {
                let Value::Array(items) = blocked_by else {
                    return Err("blocked_by must be an array of non-empty strings".to_string());
                };
                let mut blocker_ids = Vec::with_capacity(items.len());
                for item in items {
                    let Some(s) = item.as_str() else {
                        return Err("blocked_by must be an array of non-empty strings".to_string());
                    };
                    let trimmed = s.trim();
                    if trimmed.is_empty() {
                        return Err("blocked_by must be an array of non-empty strings".to_string());
                    }
                    if !blocker_ids
                        .iter()
                        .any(|existing: &String| existing.as_str() == trimmed)
                    {
                        blocker_ids.push(trimmed.to_string());
                    }
                }
                body.insert("blocker_ids".into(), json!(blocker_ids));
            }
            post_api(
                state,
                "/api/kanban/cards",
                Value::Object(body),
                crate::api::create_card,
            )
            .await
        }
        "edit_card" => {
            let mut body = Map::new();
            body.insert("card_id".into(), json!(required_string(args, "card_id")?));
            let title = optional_string(args, "title")?;
            let description = optional_string(args, "description")?;
            if title.is_none() && description.is_none() {
                return Err("title or description is required".to_string());
            }
            if let Some(title) = title {
                body.insert("title".into(), json!(title));
            }
            if let Some(description) = description {
                body.insert("description".into(), json!(description));
            }
            post_api(
                state,
                "/api/kanban/edit",
                Value::Object(body),
                crate::api::edit_card,
            )
            .await
        }
        "move_card" => {
            let mut body = Map::new();
            body.insert("card_id".into(), json!(required_string(args, "card_id")?));
            body.insert("list_id".into(), json!(required_string(args, "list_id")?));
            if let Some(position) = args.get("position").filter(|value| !value.is_null()) {
                let valid = position
                    .as_f64()
                    .is_some_and(|value| value.is_finite() && value >= 0.0);
                if !valid {
                    return Err("position must be a finite non-negative number".to_string());
                }
                body.insert("position".into(), position.clone());
            }
            post_api(
                state,
                "/api/kanban/move",
                Value::Object(body),
                crate::api::move_card,
            )
            .await
        }
        "comment_card" => {
            let mut body = Map::new();
            body.insert("card_id".into(), json!(required_string(args, "card_id")?));
            body.insert("text".into(), json!(required_string(args, "text")?));
            post_api(
                state,
                "/api/kanban/comments",
                Value::Object(body),
                crate::api::comments,
            )
            .await
        }
        "update_labels" => {
            let action = required_string(args, "action")?;
            if action != "add" && action != "remove" {
                return Err("action must be 'add' or 'remove'".to_string());
            }
            let mut body = Map::new();
            body.insert("card_id".into(), json!(required_string(args, "card_id")?));
            body.insert("action".into(), json!(action));
            body.insert("title".into(), json!(required_string(args, "title")?));
            if let Some(color) = optional_string(args, "color")? {
                body.insert("color".into(), json!(color));
            }
            post_api(
                state,
                "/api/kanban/labels",
                Value::Object(body),
                crate::api::labels,
            )
            .await
        }
        "delete_card" => {
            let body = json!({ "card_id": required_string(args, "card_id")? });
            post_api(state, "/api/kanban/delete", body, crate::api::delete_card).await
        }
        "audit_card" => {
            let body = json!({ "card_id": required_string(args, "card_id")? });
            post_api(state, "/api/kanban/audit", body, crate::api::audit_card).await
        }
        "interrupt_card" => {
            let mut body = Map::new();
            body.insert("card_id".into(), json!(required_string(args, "card_id")?));
            if let Some(text) = optional_string(args, "text")? {
                body.insert("text".into(), json!(text));
            }
            post_api(
                state,
                "/api/kanban/interrupt",
                Value::Object(body),
                crate::api::interrupt,
            )
            .await
        }
        "stop_card" => {
            let body = json!({ "card_id": required_string(args, "card_id")? });
            post_api(state, "/api/kanban/stop", body, crate::api::stop).await
        }
        "update_links" => {
            let action = required_string(args, "action")?;
            if action != "add" && action != "remove" {
                return Err("action must be 'add' or 'remove'".to_string());
            }
            let card_id = required_string(args, "card_id")?;
            let blocker_id = required_string(args, "blocker_id")?;
            post_api(
                state,
                "/api/kanban/links",
                json!({ "card_id": card_id, "blocker_id": blocker_id, "action": action }),
                crate::api::links,
            )
            .await
        }
        _ => return Err(format!("unknown tool: {name}")),
    };
    Ok(tool_result(response).await)
}

async fn post_api<F, Fut>(state: &AppState, path: &str, body: Value, handler: F) -> Response
where
    F: FnOnce(State<AppState>, Request) -> Fut,
    Fut: Future<Output = Response>,
{
    let text = serde_json::to_string(&body).unwrap_or_else(|_| "{}".to_string());
    let request = Request::builder()
        .method(Method::POST)
        .uri(path)
        .header(header::CONTENT_TYPE, "application/json")
        .header(header::CONTENT_LENGTH, text.len().to_string())
        .body(Body::from(text))
        .expect("valid in-process API request");
    handler(State(state.clone()), request).await
}

async fn tool_result(response: Response) -> Value {
    let status = response.status();
    let text = match axum::body::to_bytes(response.into_body(), usize::MAX).await {
        Ok(bytes) => String::from_utf8_lossy(&bytes).into_owned(),
        Err(err) => {
            return json!({
                "content": [{ "type": "text", "text": format!("failed to read response: {err}") }],
                "isError": true,
            });
        }
    };
    let mut result = json!({ "content": [{ "type": "text", "text": text }] });
    if !status.is_success() {
        result["isError"] = Value::Bool(true);
    }
    result
}

fn required_string(args: &Map<String, Value>, key: &str) -> Result<String, String> {
    match args.get(key) {
        Some(Value::String(value)) if !value.trim().is_empty() => Ok(value.clone()),
        Some(Value::String(_)) => Err(format!("{key} must not be empty")),
        Some(_) => Err(format!("{key} must be a string")),
        None => Err(format!("missing required parameter: {key}")),
    }
}

fn optional_string(args: &Map<String, Value>, key: &str) -> Result<Option<String>, String> {
    match args.get(key) {
        None => Ok(None),
        Some(Value::String(value)) => Ok(Some(value.clone())),
        Some(_) => Err(format!("{key} must be a string")),
    }
}

fn rpc_error(id: Value, code: i32, message: impl Into<String>) -> Value {
    json!({
        "jsonrpc": "2.0",
        "id": id,
        "error": { "code": code, "message": message.into() },
    })
}

fn json_response(value: Value) -> Response {
    Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, "application/json")
        .body(Body::from(value.to_string()))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

/// Query-string percent encoding for the in-process `RawQuery` values.
fn percent_encode(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for byte in raw.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.' | b'~') {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}

fn tool(name: &str, description: &str, input_schema: Value, annotations: Value) -> Value {
    json!({
        "name": name,
        "description": description,
        "inputSchema": input_schema,
        "annotations": annotations,
    })
}

fn object_schema(properties: Value, required: &[&str]) -> Value {
    json!({
        "type": "object",
        "properties": properties,
        "required": required,
    })
}

fn read_only() -> Value {
    json!({ "readOnlyHint": true, "destructiveHint": false })
}

fn destructive() -> Value {
    json!({ "readOnlyHint": false, "destructiveHint": true })
}

fn mutating() -> Value {
    json!({ "readOnlyHint": false, "destructiveHint": false })
}

/// The MCP tool catalog. Descriptions carry the repository guardrails so a
/// remote MCP client sees them alongside the tool's purpose.
fn tools() -> Vec<Value> {
    vec![
        tool(
            "list_boards",
            "List all boards with their columns and card counts. Read-only.",
            object_schema(json!({}), &[]),
            read_only(),
        ),
        tool(
            "get_board",
            "Get a board snapshot: columns, cards, and labels. Read-only.",
            object_schema(json!({ "board_id": { "type": "string" } }), &["board_id"]),
            read_only(),
        ),
        tool(
            "get_card",
            "Get a card's full detail, comments, labels, checklists and links. Read-only.",
            object_schema(json!({ "card_id": { "type": "string" } }), &["card_id"]),
            read_only(),
        ),
        tool(
            "create_card",
            "Create a card on a board list. Never attach the trigger label unless the user explicitly asked; never attach access:* labels — access approvals belong strictly to the user; never include session metadata (<!-- <provider>-session:<uuid> -->) in descriptions.",
            object_schema(
                json!({
                    "board_id": { "type": "string" },
                    "list_id": { "type": "string" },
                    "title": { "type": "string" },
                    "description": { "type": "string" },
                    "labels": { "type": "array", "items": { "type": "string" } },
                    "blocked_by": { "type": "array", "items": { "type": "string" }, "description": "Optional blocker card IDs on the same board." },
                }),
                &["board_id", "list_id", "title"],
            ),
            mutating(),
        ),
        tool(
            "edit_card",
            "Edit a card's title and/or description. Never strip, alter or add provider session metadata (<!-- <provider>-session:<uuid> -->) at the end of the description.",
            object_schema(
                json!({
                    "card_id": { "type": "string" },
                    "title": { "type": "string" },
                    "description": { "type": "string" },
                }),
                &["card_id"],
            ),
            destructive(),
        ),
        tool(
            "move_card",
            "Move a card to another list, optionally at a finite non-negative position. Cards never move to Done automatically — Done is user-only.",
            object_schema(
                json!({
                    "card_id": { "type": "string" },
                    "list_id": { "type": "string" },
                    "position": { "type": "number", "minimum": 0 },
                }),
                &["card_id", "list_id"],
            ),
            destructive(),
        ),
        tool(
            "comment_card",
            "Post a user comment on a card. Never include secrets or alter provider session metadata.",
            object_schema(
                json!({
                    "card_id": { "type": "string" },
                    "text": { "type": "string" },
                }),
                &["card_id", "text"],
            ),
            mutating(),
        ),
        tool(
            "update_labels",
            "Add or remove a label on a card. Never attach the trigger label unless the user explicitly asked (it starts quota-consuming agent runs); never grant or remove access:* labels — access approvals belong strictly to the user; bridge-managed labels (model:, session:, audit:, audited, audit-request) cannot be edited.",
            object_schema(
                json!({
                    "card_id": { "type": "string" },
                    "action": { "type": "string", "enum": ["add", "remove"] },
                    "title": { "type": "string" },
                    "color": { "type": "string" },
                }),
                &["card_id", "action", "title"],
            ),
            destructive(),
        ),
        tool(
            "delete_card",
            "Permanently delete a card and purge its workspace, journal, reports and attachments. Refused while a run/plan/audit is live. Destructive and irreversible.",
            object_schema(json!({ "card_id": { "type": "string" } }), &["card_id"]),
            destructive(),
        ),
        tool(
            "audit_card",
            "Request a read-only audit of a card and its subagent runs; queues an audit without moving the card. Never move a card to Done automatically.",
            object_schema(json!({ "card_id": { "type": "string" } }), &["card_id"]),
            mutating(),
        ),
        tool(
            "interrupt_card",
            "Interrupt a live card run with an optional steering message. Run control: stops the current turn and starts a follow-up when text is given. Never approve access or grant access:* labels.",
            object_schema(
                json!({
                    "card_id": { "type": "string" },
                    "text": { "type": "string" },
                }),
                &["card_id"],
            ),
            destructive(),
        ),
        tool(
            "stop_card",
            "Stop a live card run without a follow-up; the card lands in Need Action. Run control: never moves a card to Done. Never approve access or grant access:* labels.",
            object_schema(json!({ "card_id": { "type": "string" } }), &["card_id"]),
            destructive(),
        ),
        tool(
            "update_links",
            "Add or remove a dependency link so card_id is blocked by blocker_id on the same board; rejects cycles, self-links, and cross-board links; adding a blocker to a runnable card may park it in Queue.",
            object_schema(
                json!({
                    "card_id": { "type": "string" },
                    "blocker_id": { "type": "string" },
                    "action": { "type": "string", "enum": ["add", "remove"] },
                }),
                &["card_id", "blocker_id", "action"],
            ),
            destructive(),
        ),
    ]
}
