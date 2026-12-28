// Implementing the SideStore Anisette v3 protocol

use std::{collections::HashMap, fs, io::Cursor, path::PathBuf};

use async_trait::async_trait;
use base64::Engine;
use base64::engine::general_purpose;
use chrono::{DateTime, SubsecRound, Utc};
use futures_util::{SinkExt, stream::StreamExt};
use log::debug;
use plist::{Data, Dictionary};
use reqwest::{Client, ClientBuilder, RequestBuilder};
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use sha2::{Digest, Sha256};
use std::fmt::Write;
use tokio_tungstenite::{connect_async, tungstenite::Message};
use uuid::Uuid;

use crate::{AnisetteError, anisette_headers_provider::AnisetteHeadersProvider};

fn plist_to_string<T: serde::Serialize>(value: &T) -> Result<String, plist::Error> {
    plist_to_buf(value).map(|val| String::from_utf8(val).unwrap())
}

fn plist_to_buf<T: serde::Serialize>(value: &T) -> Result<Vec<u8>, plist::Error> {
    let mut buf: Vec<u8> = Vec::new();
    let writer = Cursor::new(&mut buf);
    plist::to_writer_xml(writer, &value)?;
    Ok(buf)
}

fn bin_serialize<S>(x: &[u8], s: S) -> Result<S::Ok, S::Error>
where
    S: Serializer,
{
    s.serialize_bytes(x)
}

fn bin_serialize_opt<S>(x: &Option<Vec<u8>>, s: S) -> Result<S::Ok, S::Error>
where
    S: Serializer,
{
    x.clone().map(|i| Data::new(i)).serialize(s)
}

fn bin_deserialize_opt<'de, D>(d: D) -> Result<Option<Vec<u8>>, D::Error>
where
    D: Deserializer<'de>,
{
    let s: Option<Data> = Deserialize::deserialize(d)?;
    Ok(s.map(|i| i.into()))
}

fn bin_deserialize_16<'de, D>(d: D) -> Result<[u8; 16], D::Error>
where
    D: Deserializer<'de>,
{
    let s: Data = Deserialize::deserialize(d)?;
    let s: Vec<u8> = s.into();
    Ok(s.try_into().unwrap())
}

fn encode_hex(bytes: &[u8]) -> String {
    let mut s = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        write!(&mut s, "{:02x}", b).unwrap();
    }
    s
}
fn base64_encode(data: &[u8]) -> String {
    general_purpose::STANDARD.encode(data)
}

fn base64_decode(data: &str) -> Vec<u8> {
    general_purpose::STANDARD.decode(data.trim()).unwrap()
}

#[derive(Deserialize)]
struct AnisetteClientInfo {
    client_info: String,
    user_agent: String,
}

/// 苹果登录前端（gsa.apple.com）按 X-Mme-Client-Info 概率性回 503 网页（不进账号校验）。
/// 2026-12 实测同一网络、同一时段交替各发 30 次 SRP init：
///   iloader 2.4.5 的 Mac OS X 27.2.1 身份 9/30 通过；sidestore 报的 Mac OS X 10.12.6 2/30；
///   jkcoxson 报的 macOS 27.0 0/30（OS 写成 "macOS" 的身份几乎全 503）。
/// Windows/iTunes 身份虽然 SRP init 通过率更高，但 Mac 型 anisette 服务器开通不了（-29003）、
/// 混用又是 403，不能用。所以默认不用服务器报的身份，固定用 iloader 的较新 Mac 身份；
/// 剩下的 503 由 plume_core 逐个请求重试。
/// 开通（provision）和登录必须用同一个身份，否则苹果回 -29004 environment mismatch。
pub const MAC_CLIENT_INFO: &str =
    "<MacBookPro17,1> <Mac OS X;27.2.1;26B131> <com.apple.AuthKit/1 (com.apple.akd/1.0)>";
pub const MAC_USER_AGENT: &str = "akd/1.0 CFNetwork/3896.200.61 Darwin/27.2.0";

/// 0.3.6 及以前登录的会话：继续用当时的 state.plist 和服务器报的身份，升级后不逼用户重新登录。
/// 由界面层在「已登录、但没有新身份记录」时设置；重新登录后就不再走这里
fn legacy_session() -> bool {
    std::env::var("ONEDUO_ANISETTE_LEGACY").is_ok_and(|v| v == "1")
}

/// 环境变量 ONEDUO_CLIENT_INFO=server 时改用 anisette 服务器报的身份（应急开关），默认固定身份
fn identity_override() -> Option<AnisetteClientInfo> {
    if legacy_session() {
        return None;
    }
    let which = std::env::var("ONEDUO_CLIENT_INFO").unwrap_or_default();
    if which.trim().eq_ignore_ascii_case("server") {
        return None;
    }
    Some(AnisetteClientInfo {
        client_info: MAC_CLIENT_INFO.to_string(),
        user_agent: MAC_USER_AGENT.to_string(),
    })
}

/// 读 anisette 服务器的 JSON 回复；不是 JSON 时（网页、空包、502 页）给出能看懂的错误，
/// 不再是 serde 的 "expected value at line 1 column 1"
async fn read_server_json<T: serde::de::DeserializeOwned>(
    resp: reqwest::Response,
) -> Result<T, AnisetteError> {
    let status = resp.status();
    let url = resp.url().to_string();
    let text = resp.text().await?;
    serde_json::from_str(&text).map_err(|_| {
        let snippet: String = text.split_whitespace().collect::<Vec<_>>().join(" ");
        let snippet: String = snippet.chars().take(80).collect();
        AnisetteError::ServerError(format!(
            "anisette server returned non-JSON (HTTP {}) from {}: {}",
            status.as_u16(),
            url,
            snippet
        ))
    })
}

/// 界面层指定换一份全新身份（ONEDUO_ANISETTE_RESET=1）。一个进程里只换一次：
/// 设备数据每分钟会刷新，每次都换的话，用户输验证码慢一点，登录中途身份就变了
pub(crate) fn take_reset() -> bool {
    static DONE: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
    std::env::var("ONEDUO_ANISETTE_RESET").is_ok_and(|v| v == "1")
        && !DONE.swap(true, std::sync::atomic::Ordering::SeqCst)
}

#[derive(Serialize, Deserialize)]
pub struct AnisetteState {
    #[serde(
        serialize_with = "bin_serialize",
        deserialize_with = "bin_deserialize_16"
    )]
    keychain_identifier: [u8; 16],
    #[serde(
        serialize_with = "bin_serialize_opt",
        deserialize_with = "bin_deserialize_opt"
    )]
    adi_pb: Option<Vec<u8>>,
}

impl Default for AnisetteState {
    fn default() -> Self {
        AnisetteState {
            keychain_identifier: rand::random::<[u8; 16]>(),
            adi_pb: None,
        }
    }
}

impl AnisetteState {
    pub fn new() -> AnisetteState {
        AnisetteState::default()
    }

    pub fn is_provisioned(&self) -> bool {
        self.adi_pb.is_some()
    }

    fn md_lu(&self) -> [u8; 32] {
        let mut hasher = Sha256::new();
        hasher.update(&self.keychain_identifier);
        hasher.finalize().into()
    }

    fn device_id(&self) -> String {
        Uuid::from_bytes(self.keychain_identifier).to_string()
    }
}
pub struct AnisetteClient {
    client_info: AnisetteClientInfo,
    url: String,
}

#[derive(Serialize)]
#[serde(rename_all = "PascalCase")]
struct ProvisionBodyData {
    header: Dictionary,
    request: Dictionary,
}

#[derive(Debug)]
pub struct AnisetteData {
    machine_id: String,
    one_time_password: String,
    routing_info: String,
    device_description: String,
    user_agent: String,
    local_user_id: String,
    device_unique_identifier: String,
}

impl AnisetteData {
    pub fn get_headers(&self, serial: String) -> HashMap<String, String> {
        let dt: DateTime<Utc> = Utc::now().round_subsecs(0);

        HashMap::from_iter(
            [
                (
                    "X-Apple-I-Client-Time".to_string(),
                    dt.format("%+").to_string().replace("+00:00", "Z"),
                ),
                ("X-Apple-I-SRL-NO".to_string(), serial),
                ("X-Apple-I-TimeZone".to_string(), "UTC".to_string()),
                ("X-Apple-Locale".to_string(), "en_US".to_string()),
                ("X-Apple-I-MD-RINFO".to_string(), self.routing_info.clone()),
                ("X-Apple-I-MD-LU".to_string(), self.local_user_id.clone()),
                (
                    "X-Mme-Device-Id".to_string(),
                    self.device_unique_identifier.clone(),
                ),
                ("X-Apple-I-MD".to_string(), self.one_time_password.clone()),
                ("X-Apple-I-MD-M".to_string(), self.machine_id.clone()),
                (
                    "X-Mme-Client-Info".to_string(),
                    self.device_description.clone(),
                ),
                // plume_core 取出来当登录请求的 User-Agent（和开通时一致），不进 cpd
                ("User-Agent".to_string(), self.user_agent.clone()),
            ]
            .into_iter(),
        )
    }
}

/// 苹果开通接口的 plist 回复；回的是网页（503 等）时给出能看懂的错误
fn apple_plist(text: &str, what: &str) -> Result<plist::Value, AnisetteError> {
    plist::Value::from_reader(Cursor::new(text)).map_err(|_| {
        let snippet: String = text.split_whitespace().collect::<Vec<_>>().join(" ");
        AnisetteError::ServerError(format!(
            "{what}: Apple returned non-plist: {}",
            snippet.chars().take(80).collect::<String>()
        ))
    })
}

fn make_reqwest() -> Result<Client, AnisetteError> {
    Ok(ClientBuilder::new()
        // 服务器不通时别让界面一直转圈
        .connect_timeout(std::time::Duration::from_secs(10))
        .timeout(std::time::Duration::from_secs(40))
        .http1_title_case_headers()
        .danger_accept_invalid_certs(true) // TODO: pin the apple certificate
        .build()?)
}

/// 连不上、连接中断或对方回 5xx 时隔一会儿再试，最多 3 次。只用在重发没有副作用的请求上
pub(crate) async fn send_retry(builder: RequestBuilder) -> Result<reqwest::Response, reqwest::Error> {
    const TRIES: u64 = 3;
    for n in 1..TRIES {
        let Some(b) = builder.try_clone() else { break };
        match b.send().await {
            Ok(r) if !r.status().is_server_error() => return Ok(r),
            Err(e) if e.is_timeout() && !e.is_connect() => return Err(e),
            Ok(r) => debug!("HTTP {} from {}, retry {n}", r.status(), r.url()),
            Err(e) => debug!("{e}, retry {n}"),
        }
        tokio::time::sleep(std::time::Duration::from_millis(800 * n)).await;
    }
    builder.send().await
}

impl AnisetteClient {
    pub async fn new(url: String) -> Result<AnisetteClient, AnisetteError> {
        // 默认用固定身份，此时不依赖服务器的 /v3/client_info（有的服务器这里回网页/超时）
        if let Some(client_info) = identity_override() {
            return Ok(AnisetteClient { client_info, url });
        }
        let path = format!("{}/v3/client_info", url);
        let http_client = make_reqwest()?;
        let resp = http_client.get(path).send().await?;
        let client_info = read_server_json::<AnisetteClientInfo>(resp).await?;
        Ok(AnisetteClient { client_info, url })
    }

    fn build_apple_request(
        &self,
        state: &AnisetteState,
        builder: RequestBuilder,
        client_info: &str,
    ) -> RequestBuilder {
        let dt: DateTime<Utc> = Utc::now().round_subsecs(0);

        builder
            .header("X-Mme-Client-Info", client_info)
            .header("User-Agent", &self.client_info.user_agent)
            .header("Content-Type", "text/x-xml-plist")
            .header("X-Apple-I-MD-LU", encode_hex(&state.md_lu()))
            .header("X-Mme-Device-Id", state.device_id())
            .header("X-Apple-I-Client-Time", dt.format("%+").to_string())
            .header("X-Apple-I-TimeZone", "UTC")
            .header("X-Apple-Locale", "en_US")
    }

    pub async fn get_headers(&self, state: &AnisetteState) -> Result<AnisetteData, AnisetteError> {
        let path = format!("{}/v3/get_headers", self.url);
        let http_client = make_reqwest()?;

        #[derive(Serialize)]
        struct GetHeadersBody {
            identifier: String,
            adi_pb: String,
        }
        let body = GetHeadersBody {
            identifier: base64_encode(&state.keychain_identifier),
            adi_pb: base64_encode(
                state
                    .adi_pb
                    .as_ref()
                    .ok_or(AnisetteError::AnisetteNotProvisioned)?,
            ),
        };

        #[derive(Deserialize)]
        #[serde(tag = "result")]
        enum AnisetteHeaders {
            GetHeadersError {
                message: String,
            },
            Headers {
                #[serde(rename = "X-Apple-I-MD-M")]
                machine_id: String,
                #[serde(rename = "X-Apple-I-MD")]
                one_time_password: String,
                #[serde(rename = "X-Apple-I-MD-RINFO")]
                routing_info: String,
            },
        }

        let resp = send_retry(http_client.post(path).json(&body)).await?;
        let headers = read_server_json::<AnisetteHeaders>(resp).await?;
        match headers {
            AnisetteHeaders::GetHeadersError { message } => {
                if message.contains("-45061") {
                    Err(AnisetteError::AnisetteNotProvisioned)
                } else {
                    Err(AnisetteError::ServerError(message))
                }
            }
            AnisetteHeaders::Headers {
                machine_id,
                one_time_password,
                routing_info,
            } => Ok(AnisetteData {
                machine_id,
                one_time_password,
                routing_info,
                device_description: self.client_info.client_info.clone(),
                user_agent: self.client_info.user_agent.clone(),
                local_user_id: encode_hex(&state.md_lu()),
                device_unique_identifier: state.device_id(),
            }),
        }
    }

    pub async fn provision(&self, state: &mut AnisetteState) -> Result<(), AnisetteError> {
        debug!("Provisioning Anisette");
        let http_client = make_reqwest()?;
        let resp = self
            .build_apple_request(
                &state,
                http_client.get("https://gsa.apple.com/grandslam/GsService2/lookup"),
                // 和开通、登录用同一个身份（以前这里固定报 macOS 13.1，和后面对不上）
                &self.client_info.client_info,
            )
            .send()
            .await?;
        let text = resp.text().await?;

        // 苹果前端偶尔对 lookup 回 503 网页；开通地址多年没变，拿不到就用固定地址（以前这里直接 unwrap 崩溃）
        const MID_START: &str = "https://gsa.apple.com/grandslam/MidService/startMachineProvisioning";
        const MID_FINISH: &str = "https://gsa.apple.com/grandslam/MidService/finishMachineProvisioning";
        let protocol_val = plist::Value::from_reader(Cursor::new(text.as_str())).ok();
        let urls = protocol_val
            .as_ref()
            .and_then(|v| v.as_dictionary())
            .and_then(|d| d.get("urls"))
            .and_then(|u| u.as_dictionary());
        let url_of = |key: &str, fallback: &str| {
            urls.and_then(|u| u.get(key))
                .and_then(|v| v.as_string())
                .unwrap_or(fallback)
                .to_string()
        };
        let start_provisioning_url = url_of("midStartProvisioning", MID_START);
        let end_provisioning_url = url_of("midFinishProvisioning", MID_FINISH);
        let start_provisioning_url = start_provisioning_url.as_str();
        let end_provisioning_url = end_provisioning_url.as_str();
        debug!(
            "Got provisioning urls: {} and {}",
            start_provisioning_url, end_provisioning_url
        );

        let provision_ws_url =
            format!("{}/v3/provisioning_session", self.url).replace("https://", "wss://");
        let (mut connection, _) = connect_async(&provision_ws_url).await?;

        #[derive(Deserialize)]
        #[serde(tag = "result")]
        enum ProvisionInput {
            GiveIdentifier,
            GiveStartProvisioningData,
            GiveEndProvisioningData {
                #[allow(dead_code)] // it's not even dead, rust just has problems
                cpim: String,
            },
            ProvisioningSuccess {
                #[allow(dead_code)] // it's not even dead, rust just has problems
                adi_pb: String,
            },
        }

        loop {
            // 以前连接断开后 next() 一直返回 None，这里 continue 成死循环：界面「一直转圈无响应」
            let data = match connection.next().await {
                Some(Ok(data)) => data,
                Some(Err(e)) => return Err(e.into()),
                None => {
                    return Err(AnisetteError::ServerError(
                        "anisette provisioning connection closed early".to_string(),
                    ));
                }
            };
            if data.is_text() {
                let txt = data.to_text().unwrap();
                let msg: ProvisionInput = serde_json::from_str(txt)?;
                match msg {
                    ProvisionInput::GiveIdentifier => {
                        #[derive(Serialize)]
                        struct Identifier {
                            identifier: String, // base64
                        }
                        let identifier = Identifier {
                            identifier: base64_encode(&state.keychain_identifier),
                        };
                        connection
                            .send(Message::Text(serde_json::to_string(&identifier)?.into()))
                            .await?;
                    }
                    ProvisionInput::GiveStartProvisioningData => {
                        let http_client = make_reqwest()?;
                        let body_data = ProvisionBodyData {
                            header: Dictionary::new(),
                            request: Dictionary::new(),
                        };
                        let resp = send_retry(
                            self.build_apple_request(
                                state,
                                http_client.post(start_provisioning_url),
                                &self.client_info.client_info,
                            )
                            .body(plist_to_string(&body_data)?),
                        )
                        .await?;
                        let text = resp.text().await?;

                        let protocol_val = apple_plist(&text, "startMachineProvisioning")?;
                        let spim = protocol_val
                            .as_dictionary()
                            .and_then(|d| d.get("Response"))
                            .and_then(|r| r.as_dictionary())
                            .and_then(|r| r.get("spim"))
                            .and_then(|v| v.as_string())
                            .ok_or_else(|| {
                                AnisetteError::ServerError(
                                    "startMachineProvisioning: no spim".to_string(),
                                )
                            })?;

                        debug!("GiveStartProvisioningData");
                        #[derive(Serialize)]
                        struct Spim {
                            spim: String, // base64
                        }
                        let spim = Spim {
                            spim: spim.to_string(),
                        };
                        connection
                            .send(Message::Text(serde_json::to_string(&spim)?.into()))
                            .await?;
                    }
                    ProvisionInput::GiveEndProvisioningData { cpim } => {
                        let http_client = make_reqwest()?;
                        let body_data = ProvisionBodyData {
                            header: Dictionary::new(),
                            request: Dictionary::from_iter([("cpim", cpim)].into_iter()),
                        };
                        let resp = self
                            .build_apple_request(
                                state,
                                http_client.post(end_provisioning_url),
                                &self.client_info.client_info,
                            )
                            .body(plist_to_string(&body_data)?)
                            .send()
                            .await?;
                        let text = resp.text().await?;

                        let protocol_val = apple_plist(&text, "finishMachineProvisioning")?;
                        let response = protocol_val
                            .as_dictionary()
                            .and_then(|d| d.get("Response"))
                            .and_then(|r| r.as_dictionary())
                            .ok_or_else(|| {
                                AnisetteError::ServerError(
                                    "finishMachineProvisioning: no Response".to_string(),
                                )
                            })?;

                        debug!("GiveEndProvisioningData");

                        #[derive(Serialize)]
                        struct EndProvisioning<'t> {
                            ptm: &'t str,
                            tk: &'t str,
                        }
                        let field = |k: &str| {
                            response.get(k).and_then(|v| v.as_string()).ok_or_else(|| {
                                // 苹果拒绝开通时 Response 里只有 Status（ec/em），把它带出来
                                let status = response
                                    .get("Status")
                                    .and_then(|v| v.as_dictionary())
                                    .map(|d| {
                                        format!(
                                            "ec={:?} em={:?}",
                                            d.get("ec").and_then(|v| v.as_signed_integer()),
                                            d.get("em").and_then(|v| v.as_string())
                                        )
                                    })
                                    .unwrap_or_default();
                                AnisetteError::ServerError(format!(
                                    "finishMachineProvisioning: no {k} {status}"
                                ))
                            })
                        };
                        let end_provisioning = EndProvisioning {
                            ptm: field("ptm")?,
                            tk: field("tk")?,
                        };
                        connection
                            .send(Message::Text(
                                serde_json::to_string(&end_provisioning)?.into(),
                            ))
                            .await?;
                    }
                    ProvisionInput::ProvisioningSuccess { adi_pb } => {
                        debug!("ProvisioningSuccess");
                        state.adi_pb = Some(base64_decode(&adi_pb));
                        connection.close(None).await?;
                        break;
                    }
                }
            } else if data.is_close() {
                break;
            }
        }

        if state.adi_pb.is_none() {
            return Err(AnisetteError::ServerError(
                "anisette provisioning ended without result".to_string(),
            ));
        }
        Ok(())
    }
}

/// state-<服务器+身份的哈希前 12 位>.plist
pub fn state_file_name(url: &str, client_info: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(url.trim_end_matches('/').as_bytes());
    hasher.update(b"\n");
    hasher.update(client_info.as_bytes());
    let digest = hasher.finalize();
    format!("state-{}.plist", &encode_hex(&digest)[..12])
}

pub struct RemoteAnisetteProviderV3 {
    client_url: String,
    client: Option<AnisetteClient>,
    pub state: Option<AnisetteState>,
    configuration_path: PathBuf,
    serial: String,
}

impl RemoteAnisetteProviderV3 {
    pub fn new(
        url: String,
        configuration_path: PathBuf,
        serial: String,
    ) -> RemoteAnisetteProviderV3 {
        RemoteAnisetteProviderV3 {
            client_url: url,
            client: None,
            state: None,
            configuration_path,
            serial,
        }
    }
}

#[async_trait]
impl AnisetteHeadersProvider for RemoteAnisetteProviderV3 {
    async fn get_anisette_headers(
        &mut self,
        _skip_provisioning: bool,
    ) -> Result<HashMap<String, String>, AnisetteError> {
        if self.client.is_none() {
            self.client = Some(AnisetteClient::new(self.client_url.clone()).await?);
        }
        let client = self.client.as_ref().unwrap();

        fs::create_dir_all(&self.configuration_path)?;

        // 设备身份按「anisette 服务器 + 报给苹果的身份」分文件存：换服务器/换身份时不再拿别人开通的
        // 机器数据去登录（苹果会回 -29004 environment mismatch，而且会一直卡在这个状态）
        let config_path = self.configuration_path.join(if legacy_session() {
            "state.plist".to_string()
        } else {
            state_file_name(&self.client_url, &client.client_info.client_info)
        });
        if self.state.is_none() {
            let reset = take_reset();
            self.state = Some(match plist::from_file(&config_path) {
                Ok(state) if !reset => state,
                _ => AnisetteState::new(),
            });
        }

        let state = self.state.as_mut().unwrap();
        if !state.is_provisioned() {
            client.provision(state).await?;
            plist::to_file_xml(&config_path, state)?;
        }
        let data = match client.get_headers(&state).await {
            Ok(data) => data,
            Err(err) => {
                if matches!(err, AnisetteError::AnisetteNotProvisioned) {
                    state.adi_pb = None;
                    client.provision(state).await?;
                    plist::to_file_xml(config_path, state)?;
                    client.get_headers(&state).await?
                } else {
                    return Err(err);
                }
            }
        };
        Ok(data.get_headers(self.serial.clone()))
    }
}

#[cfg(test)]
mod tests {
    use crate::anisette_headers_provider::AnisetteHeadersProvider;
    use crate::remote_anisette_v3::RemoteAnisetteProviderV3;
    use crate::{AnisetteError, DEFAULT_ANISETTE_URL_V3};
    use log::info;

    #[test]
    fn state_file_is_per_server_and_identity() {
        use super::{MAC_CLIENT_INFO, state_file_name};
        let a = state_file_name("https://ani.sidestore.io", MAC_CLIENT_INFO);
        assert_eq!(a, state_file_name("https://ani.sidestore.io/", MAC_CLIENT_INFO));
        assert_ne!(a, state_file_name("https://mac-ani.jkcoxson.com", MAC_CLIENT_INFO));
        assert_ne!(a, state_file_name("https://ani.sidestore.io", "other"));
        assert_ne!(a, "state.plist");
    }

    /// 本机假服务器：前 fails 次回 502，之后回 200
    fn serve(fails: usize) -> (String, std::sync::Arc<std::sync::atomic::AtomicUsize>) {
        use std::io::{Read, Write};
        use std::sync::atomic::{AtomicUsize, Ordering};
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/", l.local_addr().unwrap());
        let hits = std::sync::Arc::new(AtomicUsize::new(0));
        let h = hits.clone();
        std::thread::spawn(move || {
            for c in l.incoming() {
                let mut c = c.unwrap();
                let _ = c.read(&mut [0u8; 4096]);
                let code = if h.fetch_add(1, Ordering::SeqCst) < fails { 502 } else { 200 };
                let _ = write!(c, "HTTP/1.1 {code} X\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
            }
        });
        (url, hits)
    }

    #[tokio::test]
    async fn send_retry_recovers_and_gives_up() {
        use std::sync::atomic::Ordering;
        for (fails, code, count) in [(0, 200, 1), (2, 200, 3), (9, 502, 3)] {
            let (url, hits) = serve(fails);
            let r = super::send_retry(super::make_reqwest().unwrap().post(url).body("x")).await.unwrap();
            assert_eq!((r.status().as_u16(), hits.load(Ordering::SeqCst)), (code, count));
        }
        let closed = super::make_reqwest().unwrap().get("http://127.0.0.1:9/");
        assert!(super::send_retry(closed).await.is_err());
    }

    #[tokio::test]
    async fn fetch_anisette_remote_v3() -> Result<(), AnisetteError> {
        crate::tests::init_logger();

        let mut provider = RemoteAnisetteProviderV3::new(
            DEFAULT_ANISETTE_URL_V3.to_string(),
            "anisette_test".into(),
            "0".to_string(),
        );
        info!(
            "Remote headers: {:?}",
            (&mut provider as &mut dyn AnisetteHeadersProvider)
                .get_authentication_headers()
                .await?
        );
        Ok(())
    }
}
