use halna_native::life::{context_from_snapshot, now, ts, Engine, Error, LiveEngine};
use serde_json::{json, Value};
use std::{
    io::{self, BufRead, Read},
    path::PathBuf,
    time::Duration,
};
use tiny_http::{Header, Response, Server, StatusCode};
fn header(req: &tiny_http::Request, name: &'static str) -> String {
    req.headers()
        .iter()
        .find(|h| h.field.equiv(name))
        .map(|h| h.value.to_string())
        .unwrap_or_default()
}
fn main() {
    if let Err(e) = run() {
        eprintln!("生活服务启动失败: {}", e.message);
        std::process::exit(1);
    }
}
fn run() -> Result<(), Error> {
    let args: Vec<String> = std::env::args().collect();
    let val = |key: &str| {
        args.iter()
            .position(|s| s == key)
            .and_then(|i| args.get(i + 1))
            .cloned()
    };
    let root = val("--root").map(PathBuf::from).unwrap_or_else(|| {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .into()
    });
    let database = val("--database")
        .map(PathBuf::from)
        .unwrap_or(root.join("runtime/life.sqlite3"));
    let engine = Engine::new(
        &root,
        database,
        args.iter().any(|a| a == "--hermes-connected"),
    )?;
    if args.iter().any(|a| a == "--eval") {
        let mut live = LiveEngine::new(engine);
        for line in io::stdin().lock().lines() {
            let line = line?;
            if line.trim().is_empty() {
                continue;
            }
            let r = serde_json::from_str::<Value>(&line)
                .map_err(Error::from)
                .and_then(|r| {
                    let t = r["at"]
                        .as_str()
                        .map(halna_native::life::parse)
                        .transpose()?
                        .unwrap_or_else(now);
                    match r["op"].as_str().unwrap_or("") {
                        "live_snapshot" => live.snapshot(t),
                        "live_context" => Ok(context_from_snapshot(&live.snapshot(t)?)),
                        "live_deadline" => Ok(json!(live.deadline().map(ts))),
                        _ => {
                            let result = live.engine.eval(&r);
                            if ["command", "advance", "snapshot", "context"]
                                .contains(&r["op"].as_str().unwrap_or(""))
                            {
                                live.invalidate();
                            }
                            result
                        }
                    }
                });
            println!(
                "{}",
                match r {
                    Ok(v) => v,
                    Err(e) =>
                        json!({"error":if e.status==409{"conflict"}else{"invalid_request"},"message":e.message,"status":e.status}),
                }
            );
        }
        return Ok(());
    }
    if args.iter().any(|a| a == "--snapshot") {
        println!("{}", engine.advance(now())?);
        return Ok(());
    }
    let port = val("--port")
        .unwrap_or_else(|| "9120".into())
        .parse::<u16>()
        .map_err(|_| Error::invalid("port must be an integer"))?;
    let server = Server::http(("127.0.0.1", port)).map_err(|e| Error {
        status: 500,
        message: e.to_string(),
    })?;
    let mut live = LiveEngine::new(engine);
    live.snapshot(now())?;
    println!("生活程序 Rust 服务已启动：http://127.0.0.1:{port}");
    loop {
        if let Err(e) = live.snapshot(now()) {
            eprintln!("生活同步失败: {}", e.message);
        }
        // Wait for an HTTP request or the next scheduled edge; the 60s cap only
        // checks wall-clock jumps and never rewrites state in a valid interval.
        let wait = live
            .deadline()
            .map(|t| (t - now()).num_milliseconds().clamp(100, 60000) as u64)
            .unwrap_or(1000);
        if let Some(mut req) = server
            .recv_timeout(Duration::from_millis(wait))
            .map_err(|e| Error {
                status: 500,
                message: e.to_string(),
            })?
        {
            let host = header(&req, "Host");
            let parsed = url::Url::parse(&format!("http://{host}"));
            let local = parsed
                .as_ref()
                .ok()
                .and_then(|u| u.host_str())
                .map(|h| ["127.0.0.1", "localhost", "[::1]", "::1"].contains(&h))
                .unwrap_or(false);
            let url = url::Url::parse(&format!("http://127.0.0.1{}", req.url()));
            let mut mime = "application/json; charset=utf-8";
            let result: Result<Vec<u8>, Error> = (|| {
                if !local {
                    return Err(Error {
                        status: 403,
                        message: "local_host_required".into(),
                    });
                }
                let url = url.map_err(|_| Error::invalid("invalid URL"))?;
                let q: std::collections::HashMap<String, String> =
                    url.query_pairs().into_owned().collect();
                let snapshot = live.snapshot(now())?;
                let e = &live.engine;
                let v = if req.method().as_str() == "GET" {
                    match url.path() {
                        "/" | "/index.html" => {
                            mime = "text/html; charset=utf-8";
                            return Ok(std::fs::read(e.root.join("web/index.html"))?);
                        }
                        "/api/v1/health" => {
                            json!({"ok":true,"schema":"halna.life.v1","hermes_connected":e.connected})
                        }
                        "/api/v1/snapshot" => snapshot,
                        "/api/v1/context" => context_from_snapshot(&snapshot),
                        "/api/v1/timeline" => {
                            let day = q
                                .get("date")
                                .cloned()
                                .unwrap_or_else(|| now().date_naive().to_string());
                            e.eval(&json!({"op":"timeline","date":day}))?
                        }
                        "/api/v1/inventory" => e.inventory()?,
                        "/api/v1/events" => e.events(
                            q.get("limit")
                                .map(|s| s.parse::<i64>())
                                .transpose()
                                .map_err(|_| Error::invalid("invalid limit"))?
                                .unwrap_or(50),
                        )?,
                        "/api/v1/rules" => {
                            json!({"config":e.config,"catalog":e.catalog,"activity_states":e.hints})
                        }
                        "/api/v1/objects" => e.objects_catalog(
                            q.get("room").map(String::as_str),
                            q.get("category").map(String::as_str),
                            q.get("handheld").map(String::as_str),
                        )?,
                        "/api/v1/openapi.json" => {
                            serde_json::from_slice(&std::fs::read(e.root.join("openapi.json"))?)?
                        }
                        _ => {
                            return Err(Error {
                                status: 404,
                                message: "not_found".into(),
                            })
                        }
                    }
                } else if req.method().as_str() == "POST" {
                    let origin = header(&req, "Origin");
                    if !origin.is_empty()
                        && origin != format!("http://{host}")
                        && origin != format!("https://{host}")
                    {
                        return Err(Error {
                            status: 403,
                            message: "origin_mismatch".into(),
                        });
                    }
                    if !header(&req, "Content-Type").starts_with("application/json") {
                        return Err(Error {
                            status: 415,
                            message: "json_required".into(),
                        });
                    }
                    let length = header(&req, "Content-Length").parse::<usize>().unwrap_or(0);
                    if length == 0 || length > 16384 {
                        return Err(Error {
                            status: 413,
                            message: "body_size".into(),
                        });
                    }
                    let mut body = vec![];
                    std::io::Read::take(req.as_reader(), 16385).read_to_end(&mut body)?;
                    if body.len() > 16384 || body.len() != length {
                        return Err(Error {
                            status: 413,
                            message: "body_size".into(),
                        });
                    }
                    let p: Value = serde_json::from_slice(&body)?;
                    match url.path() {
                        "/api/v1/commands" => {
                            let result = e.command(&p, now())?;
                            live.invalidate();
                            result
                        }
                        "/api/v1/tick" => {
                            live.invalidate();
                            live.snapshot(now())?
                        }
                        _ => {
                            return Err(Error {
                                status: 404,
                                message: "not_found".into(),
                            })
                        }
                    }
                } else {
                    return Err(Error {
                        status: 405,
                        message: "method_not_allowed".into(),
                    });
                };
                Ok(serde_json::to_vec(&v)?)
            })();
            let (status, body) = match result {
                Ok(body) => (200, body),
                Err(e) => {
                    mime = "application/json; charset=utf-8";
                    let code = match e.status {
                        409 => "conflict",
                        422 => "invalid_request",
                        500 => "internal_error",
                        _ => &e.message,
                    };
                    (e.status,serde_json::to_vec(&json!({"error":code,"message":if e.status==500{"内部错误，请检查本地运行日志"}else{&e.message}})).unwrap())
                }
            };
            let mut response = Response::from_data(body).with_status_code(StatusCode(status));
            for (k, v) in [
                ("Content-Type", mime),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
            ] {
                response.add_header(Header::from_bytes(k, v).unwrap());
            }
            if let Some(deadline) = live.deadline() {
                response
                    .add_header(Header::from_bytes("X-Halna-Next-Update", ts(deadline)).unwrap());
            }
            let _ = req.respond(response);
        }
    }
}
