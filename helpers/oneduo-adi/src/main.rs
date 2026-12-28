//! 本机设备身份组件：在 Unicorn 里跑苹果的 Mac CoreADI，一行一个 JSON 请求 / 回复。
//! 不联网、不写文件：和苹果的通信、状态保存都由调用方（plumesign）负责。

use std::io::{self, BufRead, Write};

use adi_core::{CoreAdi, Error, STORE_DIR};
use base64::{engine::general_purpose::STANDARD as B64, Engine};
use serde_json::{json, Value};

const DS_ID: i64 = -2;

fn text<'a>(req: &'a Value, key: &str) -> Result<&'a str, String> {
    req[key].as_str().ok_or_else(|| format!("missing field: {key}"))
}

fn bytes(req: &Value, key: &str) -> Result<Vec<u8>, String> {
    B64.decode(text(req, key)?).map_err(|e| format!("bad base64 in {key}: {e}"))
}

fn number(req: &Value, key: &str) -> Result<u64, String> {
    req[key].as_u64().ok_or_else(|| format!("missing number: {key}"))
}

fn adi_error(e: Error) -> String {
    match e {
        Error::NotProvisioned => "not_provisioned".to_string(),
        other => other.to_string(),
    }
}

fn files(adi: &CoreAdi) -> Value {
    adi.store_files().into_iter().map(|(name, data)| json!([name, B64.encode(data)])).collect()
}

fn open(req: &Value) -> Result<CoreAdi, String> {
    let image = std::fs::read(text(req, "library")?).map_err(|e| format!("library: {e}"))?;
    let uuid: [u8; 16] = bytes(req, "host_uuid")?.try_into().map_err(|_| "host_uuid is not 16 bytes")?;
    let mut adi = CoreAdi::new(&image).map_err(adi_error)?;
    adi.set_host_uuid(uuid);
    for f in req["files"].as_array().into_iter().flatten() {
        let (Some(name), Some(data)) = (f[0].as_str(), f[1].as_str()) else {
            return Err("bad store entry".into());
        };
        adi.store_put(name, &B64.decode(data).map_err(|e| format!("bad store entry: {e}"))?);
    }
    Ok(adi)
}

fn run(adi: &mut CoreAdi, req: &Value) -> Result<Value, String> {
    match text(req, "op")? {
        "headers" => {
            let h = adi.headers(DS_ID).map_err(adi_error)?;
            Ok(json!({"mid": B64.encode(h.mid), "otp": B64.encode(h.otp), "routing": h.routing, "files": files(adi)}))
        }
        "begin" => {
            let (cpim, session) = adi.provisioning_begin(DS_ID, &bytes(req, "spim")?).map_err(adi_error)?;
            Ok(json!({"cpim": B64.encode(cpim), "session": session}))
        }
        "finish" => {
            let session = u32::try_from(number(req, "session")?).map_err(|e| e.to_string())?;
            adi.provisioning_finish(DS_ID, session, &bytes(req, "ptm")?, &bytes(req, "tk")?, number(req, "routing")?)
                .map_err(adi_error)?;
            // 整机版 adi.pb 会挡住新的按用户存的那份，留着就一直显示没开通
            adi.vm().files_mut().remove(&format!("{STORE_DIR}/adi.pb"));
            Ok(json!({"files": files(adi)}))
        }
        op => Err(format!("unknown op: {op}")),
    }
}

fn main() {
    let mut adi: Option<CoreAdi> = None;
    let mut out = io::stdout().lock();
    for line in io::stdin().lock().lines() {
        let Ok(line) = line else { break };
        let result = serde_json::from_str::<Value>(&line).map_err(|e| format!("bad request: {e}")).and_then(|req| {
            if req["op"] == "open" {
                adi = Some(open(&req)?);
                return Ok(json!({}));
            }
            run(adi.as_mut().ok_or("not open")?, &req)
        });
        let reply = match result {
            Ok(mut v) => {
                v["ok"] = json!(true);
                v
            }
            Err(e) => json!({"ok": false, "error": e}),
        };
        if writeln!(out, "{reply}").and_then(|_| out.flush()).is_err() {
            break;
        }
    }
}
