//! 本机设备身份：由随包的独立程序 oneduo-adi 在这台电脑上运行苹果的 Mac CoreADI，不经过第三方服务器。
//!
//! 分工：oneduo-adi 只做计算（不联网、不写文件）；向苹果开通身份、下载组件、保存状态都在这里。
//! 开通流程和身份字段参考 jbisfun/omnisette（MPL-2.0）与 sacca97/os-findmy-e 的说明。

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{Receiver, channel};
use std::time::Duration;

use base64::{Engine, engine::general_purpose::STANDARD as B64};
use chrono::{SubsecRound, Utc};
use plist::Dictionary;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::remote_anisette_v3::{send_retry, take_reset};
use crate::{AnisetteError, anisette_headers_provider::AnisetteHeadersProvider};

/// ONEDUO_ANISETTE_URL 填这个值 = 用本机生成的身份
pub const LOCAL: &str = "local";
pub const STATE_FILE: &str = "local-adi.json";

/// 开通和登录必须报同一个身份。系统名要写 "Mac OS X"，写 "macOS" 会被苹果前端回 503
const CLIENT_INFO: &str =
    "<MacBookPro18,3> <Mac OS X;26.6;25F84> <com.apple.AuthKit/1 (com.apple.akd/1.0)>";
const USER_AGENT: &str = "AuthKit/1 (Macintosh; OS X 26.6) (com.apple.akd/1.0)";
const APPLE_ROOT: &[u8] = include_bytes!("../../../crates/plume_core/src/apple_root.der");

/// 苹果 iTunes 12.8.3 安装包里 CoreADI 所在的那一段，只取这一段，下载后核对哈希
const LIBRARY_URL: &str = "https://secure-appldnld.apple.com/itunes12/041-56365-20210413-79A5AC6D-6B0A-46EC-B399-5A381183E3BE/iTunes12.8.3.dmg";
const LIBRARY_OFFSET: u64 = 184_678_769;
const LIBRARY_LENGTH: usize = 3_471_595;
const LIBRARY_ENTRY: &str = "System/Library/PrivateFrameworks/CoreADI.framework/Versions/A/CoreADI";
const LIBRARY_SHA256: &str = "2eafc3c79c7f41a8afbfbeaaf23ee5dab5ad5bda55ec8e54dbc0ddf1d20ce630";

fn fail(tag: &str, detail: impl std::fmt::Display) -> AnisetteError {
    AnisetteError::ServerError(format!("{tag}: {detail}"))
}

/// reqwest 的报错只写「error sending request」，真正的原因（连不上、证书、超时）在下一层
fn chain(e: &dyn std::error::Error) -> String {
    let mut text = e.to_string();
    let mut next = e.source();
    while let Some(e) = next {
        text = format!("{text}: {e}");
        next = e.source();
    }
    text
}

fn sha256(data: &[u8]) -> String {
    hex::encode(Sha256::digest(data))
}

/// 先写临时文件再改名，中途断电或两个进程同时写都不会留下半份
fn write_atomic(path: &Path, data: &[u8]) -> Result<(), AnisetteError> {
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir)?;
    }
    let tmp = path.with_extension(format!("{}.tmp", std::process::id()));
    std::fs::write(&tmp, data)?;
    std::fs::rename(&tmp, path)?;
    Ok(())
}

// MARK: 苹果组件

/// 安装包那一段是 gzip 压缩的 cpio（odc 格式），取出 CoreADI 的 x86_64 部分
fn extract_library(payload: &[u8]) -> Option<Vec<u8>> {
    let mut cpio = Vec::new();
    flate2::read::GzDecoder::new(payload).take(64 << 20).read_to_end(&mut cpio).ok()?;
    let octal = |b: &[u8]| usize::from_str_radix(std::str::from_utf8(b).ok()?, 8).ok();
    let mut at = 0usize;
    let fat = loop {
        let h = cpio.get(at..at.checked_add(76)?)?;
        if &h[..6] != b"070707" {
            return None;
        }
        let data_at = at.checked_add(76)?.checked_add(octal(&h[59..65])?)?;
        let end = data_at.checked_add(octal(&h[65..76])?)?;
        let name = cpio.get(at + 76..data_at)?.strip_suffix(&[0])?;
        let name = std::str::from_utf8(name).ok()?;
        if name.trim_start_matches("./") == LIBRARY_ENTRY {
            break cpio.get(data_at..end)?;
        }
        if name == "TRAILER!!!" {
            return None;
        }
        at = end;
    };
    let word = |o: usize| Some(u32::from_be_bytes(fat.get(o..o.checked_add(4)?)?.try_into().ok()?));
    if word(0)? != 0xcafe_babe {
        return None;
    }
    let slice = (0..word(4)?.min(16) as usize).map(|i| 8 + i * 20).find(|e| word(*e) == Some(0x0100_0007))?;
    let start = word(slice + 8)? as usize;
    let library = fat.get(start..start.checked_add(word(slice + 12)? as usize)?)?;
    (sha256(library) == LIBRARY_SHA256).then(|| library.to_vec())
}

async fn download_library() -> Result<Vec<u8>, AnisetteError> {
    let client = reqwest::ClientBuilder::new()
        .connect_timeout(Duration::from_secs(15))
        .timeout(Duration::from_secs(300))
        .no_gzip()
        .build()?;
    let mut last = String::new();
    for n in 1..=3u64 {
        let range = format!("bytes={LIBRARY_OFFSET}-{}", LIBRARY_OFFSET + LIBRARY_LENGTH as u64 - 1);
        match client.get(LIBRARY_URL).header("Range", range).send().await {
            Ok(r) if r.status() == reqwest::StatusCode::PARTIAL_CONTENT => match r.bytes().await {
                Ok(b) => match extract_library(&b) {
                    Some(library) => return Ok(library),
                    None => last = format!("content check failed ({} bytes)", b.len()),
                },
                Err(e) => last = chain(&e),
            },
            Ok(r) => last = format!("HTTP {}", r.status()),
            Err(e) => last = chain(&e),
        }
        log::debug!("component download attempt {n}: {last}");
        tokio::time::sleep(Duration::from_secs(n)).await;
    }
    Err(fail("LOCAL_ADI_DOWNLOAD", last))
}

/// 随安装包带的那份，和 oneduo-adi 放在一起。压缩存放：打包签名会改写包里的 Mach-O，直接放哈希就变了
fn bundled_library(path: &Path) -> Option<Vec<u8>> {
    let mut library = Vec::new();
    flate2::read::GzDecoder::new(std::fs::File::open(path).ok()?).take(16 << 20).read_to_end(&mut library).ok()?;
    (sha256(&library) == LIBRARY_SHA256).then_some(library)
}

/// 组件的路径；没有或损坏就用随包的那份，随包的也不能用才从苹果官网取
async fn ensure_library(root: &Path) -> Result<PathBuf, AnisetteError> {
    let path = root.join("lib").join("mac").join("CoreADI");
    if std::fs::read(&path).is_ok_and(|b| sha256(&b) == LIBRARY_SHA256) {
        return Ok(path);
    }
    let library = match bundled_library(&helper_path()?.with_file_name("CoreADI.gz")) {
        Some(library) => library,
        None => {
            log::info!("随包的登录组件不能用，正在从苹果官网下载（约 3.5MB）…");
            download_library().await?
        }
    };
    write_atomic(&path, &library)?;
    Ok(path)
}

// MARK: oneduo-adi 子进程

fn helper_path() -> Result<PathBuf, AnisetteError> {
    if let Some(p) = std::env::var_os("ONEDUO_ADI").filter(|p| !p.is_empty()) {
        return Ok(p.into());
    }
    let name = if cfg!(windows) { "oneduo-adi.exe" } else { "oneduo-adi" };
    Ok(std::env::current_exe()?.with_file_name(name))
}

struct Helper {
    child: Child,
    stdin: ChildStdin,
    replies: Receiver<String>,
}

impl Helper {
    fn start(exe: &Path) -> Result<Helper, AnisetteError> {
        let mut cmd = Command::new(exe);
        cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null());
        #[cfg(windows)]
        std::os::windows::process::CommandExt::creation_flags(&mut cmd, 0x0800_0000); // CREATE_NO_WINDOW
        let mut child = cmd.spawn().map_err(|e| fail("LOCAL_ADI_HELPER", e))?;
        let stdin = child.stdin.take().ok_or(AnisetteError::Misc)?;
        let stdout = child.stdout.take().ok_or(AnisetteError::Misc)?;
        let (tx, replies) = channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                if tx.send(line).is_err() {
                    break;
                }
            }
        });
        Ok(Helper { child, stdin, replies })
    }

    fn call(&mut self, request: Value) -> Result<Value, AnisetteError> {
        writeln!(self.stdin, "{request}")
            .and_then(|_| self.stdin.flush())
            .map_err(|e| fail("LOCAL_ADI_HELPER", e))?;
        let line = self
            .replies
            .recv_timeout(Duration::from_secs(60))
            .map_err(|_| fail("LOCAL_ADI_HELPER", "exited or timed out"))?;
        let reply: Value = serde_json::from_str(&line)?;
        if reply["ok"] == true {
            return Ok(reply);
        }
        match reply["error"].as_str() {
            Some("not_provisioned") => Err(AnisetteError::AnisetteNotProvisioned),
            e => Err(fail("LOCAL_ADI_HELPER", e.unwrap_or("bad reply"))),
        }
    }
}

impl Drop for Helper {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

// MARK: 身份和状态

/// 一台「设备」：随机生成一次就固定下来，和开通结果存在同一个文件里
#[derive(Serialize, Deserialize, Clone)]
struct State {
    host_uuid: String,
    device_id: String,
    local_user_id: String,
    serial: String,
    /// CoreADI 的存储文件：[名字, base64]
    #[serde(default)]
    files: Value,
}

impl State {
    fn new() -> State {
        const SERIAL: &[u8] = b"0123456789ABCDEFGHJKLMNPQRSTUVWXYZ";
        let serial: String = (0..9).map(|_| SERIAL[rand::random::<usize>() % SERIAL.len()] as char).collect();
        State {
            host_uuid: B64.encode(rand::random::<[u8; 16]>()),
            device_id: format!("00006000-{}", hex::encode_upper(rand::random::<[u8; 8]>())),
            local_user_id: hex::encode_upper(rand::random::<[u8; 16]>()),
            serial: format!("C02{serial}"),
            files: json!([]),
        }
    }

    fn load(path: &Path) -> Option<State> {
        serde_json::from_slice(&std::fs::read(path).ok()?).ok()
    }

    fn save(&self, path: &Path) -> Result<(), AnisetteError> {
        write_atomic(path, &serde_json::to_vec(self)?)
    }

    fn headers(&self) -> HashMap<String, String> {
        let time = Utc::now().round_subsecs(0).format("%Y-%m-%dT%H:%M:%SZ").to_string();
        [
            ("X-Mme-Device-Id", self.device_id.clone()),
            ("X-Apple-I-MD-LU", B64.encode(&self.local_user_id)),
            ("X-Apple-I-SRL-NO", self.serial.clone()),
            ("X-Mme-Client-Info", CLIENT_INFO.to_string()),
            ("User-Agent", USER_AGENT.to_string()),
            ("X-Apple-I-Client-Time", time),
            ("X-Apple-I-TimeZone", "UTC".to_string()),
            ("X-Apple-Locale", "en_US".to_string()),
        ]
        .into_iter()
        .map(|(k, v)| (k.to_string(), v))
        .collect()
    }
}

// MARK: 向苹果开通

const MID_START: &str = "https://gsa.apple.com/grandslam/MidService/startMachineProvisioning";
const MID_FINISH: &str = "https://gsa.apple.com/grandslam/MidService/finishMachineProvisioning";

async fn mid_request(client: &reqwest::Client, url: &str, request: Dictionary) -> Result<Dictionary, AnisetteError> {
    let body = Dictionary::from_iter([("Header", Dictionary::new()), ("Request", request)]);
    let mut xml = Vec::new();
    plist::to_writer_xml(&mut xml, &body)?;
    let resp = send_retry(client.post(url).header("Content-Type", "text/x-xml-plist").body(xml)).await?;
    let status = resp.status();
    parse_mid(&resp.bytes().await?).map_err(|e| fail("LOCAL_ADI_PROVISION", format!("HTTP {} {e}", status.as_u16())))
}

fn parse_mid(bytes: &[u8]) -> Result<Dictionary, String> {
    let outer: Dictionary = plist::from_bytes(bytes).map_err(|_| "not a plist".to_string())?;
    let response = outer.get("Response").and_then(|v| v.as_dictionary()).ok_or("no Response")?;
    let status = response.get("Status").and_then(|v| v.as_dictionary()).ok_or("no Status")?;
    match status.get("ec").and_then(|v| v.as_signed_integer()) {
        Some(0) => Ok(response.clone()),
        ec => Err(format!("ec={ec:?} em={:?}", status.get("em").and_then(|v| v.as_string()))),
    }
}

/// 字段可能是 base64 字符串，也可能是二进制，统一成 base64
fn b64_field(d: &Dictionary, key: &str) -> Result<String, AnisetteError> {
    match d.get(key) {
        Some(plist::Value::String(s)) => Ok(s.split_whitespace().collect()),
        Some(plist::Value::Data(b)) => Ok(B64.encode(b)),
        _ => Err(fail("LOCAL_ADI_PROVISION", format!("no {key}"))),
    }
}

async fn provision(helper: &mut Helper, state: &mut State) -> Result<(), AnisetteError> {
    let mut headers = reqwest::header::HeaderMap::new();
    for (k, v) in state.headers() {
        let name = reqwest::header::HeaderName::from_bytes(k.as_bytes()).map_err(|_| AnisetteError::Misc)?;
        headers.insert(name, v.parse().map_err(|_| AnisetteError::Misc)?);
    }
    let client = reqwest::ClientBuilder::new()
        .add_root_certificate(reqwest::Certificate::from_der(APPLE_ROOT)?)
        .default_headers(headers)
        .connect_timeout(Duration::from_secs(10))
        .timeout(Duration::from_secs(40))
        .http1_title_case_headers()
        .build()?;
    let start = mid_request(&client, MID_START, Dictionary::new()).await?;
    let begun = helper.call(json!({"op": "begin", "spim": b64_field(&start, "spim")?}))?;
    let cpim = begun["cpim"].as_str().unwrap_or_default().to_string();
    let done = mid_request(&client, MID_FINISH, Dictionary::from_iter([("cpim", cpim)])).await?;
    let routing = done
        .get("X-Apple-I-MD-RINFO")
        .and_then(|v| v.as_unsigned_integer().or_else(|| v.as_string()?.parse().ok()))
        .ok_or_else(|| fail("LOCAL_ADI_PROVISION", "no routing"))?;
    let finished = helper.call(json!({"op": "finish", "session": begun["session"],
        "ptm": b64_field(&done, "ptm")?, "tk": b64_field(&done, "tk")?, "routing": routing}))?;
    state.files = finished["files"].clone();
    Ok(())
}

pub struct LocalMacProvider {
    root: PathBuf,
}

impl LocalMacProvider {
    pub fn new(root: PathBuf) -> LocalMacProvider {
        LocalMacProvider { root }
    }
}

#[async_trait::async_trait]
impl AnisetteHeadersProvider for LocalMacProvider {
    async fn get_anisette_headers(&mut self, _skip: bool) -> Result<HashMap<String, String>, AnisetteError> {
        let library = ensure_library(&self.root).await?;
        let state_path = self.root.join(STATE_FILE);
        let mut state = match State::load(&state_path) {
            Some(s) if !take_reset() => s,
            _ => State::new(),
        };
        let mut helper = Helper::start(&helper_path()?)?;
        helper.call(json!({"op": "open", "library": library, "host_uuid": state.host_uuid, "files": state.files}))?;
        let reply = match helper.call(json!({"op": "headers"})) {
            Err(AnisetteError::AnisetteNotProvisioned) => {
                log::info!("正在本机生成设备身份…");
                provision(&mut helper, &mut state).await?;
                helper.call(json!({"op": "headers"}))?
            }
            other => other?,
        };
        state.files = reply["files"].clone();
        state.save(&state_path)?;
        let (Some(mid), Some(otp), Some(routing)) =
            (reply["mid"].as_str(), reply["otp"].as_str(), reply["routing"].as_u64())
        else {
            return Err(fail("LOCAL_ADI_HELPER", "incomplete reply"));
        };
        if mid.is_empty() || otp.is_empty() {
            return Err(fail("LOCAL_ADI_HELPER", "empty reply"));
        }
        let mut headers = state.headers();
        headers.insert("X-Apple-I-MD-M".into(), mid.into());
        headers.insert("X-Apple-I-MD".into(), otp.into());
        headers.insert("X-Apple-I-MD-RINFO".into(), routing.to_string());
        Ok(headers)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn state_round_trips_and_new_ones_differ() {
        let dir = std::env::temp_dir().join(format!("oneduo-adi-{}", uuid::Uuid::new_v4()));
        let path = dir.join(STATE_FILE);
        assert!(State::load(&path).is_none());
        let mut a = State::new();
        a.files = json!([["x.pb", "AAEC"]]);
        a.save(&path).unwrap();
        let b = State::load(&path).unwrap();
        assert_eq!((&a.device_id, &a.host_uuid, &a.files), (&b.device_id, &b.host_uuid, &b.files));
        assert_ne!(a.device_id, State::new().device_id);
        let h = b.headers();
        assert_eq!((h["X-Mme-Device-Id"].len(), h["X-Apple-I-SRL-NO"].len()), (25, 12));
        assert!(h["X-Mme-Client-Info"].contains("<Mac OS X;"));
        std::fs::write(&path, b"broken").unwrap();
        assert!(State::load(&path).is_none());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn bad_downloads_are_rejected() {
        let gz = |data: &[u8]| {
            let mut e = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
            e.write_all(data).unwrap();
            e.finish().unwrap()
        };
        let entry = |name: &str, data: &[u8]| {
            let mut v = format!("070707{:053o}{:06o}{:011o}{name}\0", 0, name.len() + 1, data.len()).into_bytes();
            v.extend(data);
            v
        };
        let mut huge = vec![0u8; 28];
        huge[..4].copy_from_slice(&0xcafe_babe_u32.to_be_bytes());
        huge[7] = 1;
        huge[8..12].copy_from_slice(&0x0100_0007_u32.to_be_bytes());
        huge[16..24].fill(0xff);
        for bad in [vec![], b"<html>".to_vec(), gz(b""), gz(&[b'0'; 200]), gz(&entry("TRAILER!!!", b"")),
            gz(&entry(LIBRARY_ENTRY, b"short")), gz(&entry(LIBRARY_ENTRY, &huge))] {
            assert!(extract_library(&bad).is_none());
            let file = std::env::temp_dir().join(format!("oneduo-gz-{}", uuid::Uuid::new_v4()));
            assert!(bundled_library(&file).is_none());
            std::fs::write(&file, &bad).unwrap();
            assert!(bundled_library(&file).is_none());
            std::fs::remove_file(&file).unwrap();
        }
    }

    #[test]
    fn apple_refusal_is_reported() {
        let xml = |ec: i32| format!("<?xml version=\"1.0\"?><plist version=\"1.0\"><dict><key>Response</key><dict><key>Status</key><dict><key>ec</key><integer>{ec}</integer><key>em</key><string>no</string></dict></dict></dict></plist>");
        assert!(parse_mid(xml(0).as_bytes()).is_ok());
        assert!(parse_mid(xml(-80015).as_bytes()).unwrap_err().contains("-80015"));
        assert!(parse_mid(b"<html>").is_err());
    }
}
