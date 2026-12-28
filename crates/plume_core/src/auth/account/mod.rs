mod login;
mod token;
mod two_factor_auth;

use aes::cipher::BlockModeDecrypt;
use cbc::cipher::{KeyIvInit, block_padding::Pkcs7};
use hmac::{Hmac, KeyInit, Mac};
use reqwest::Response;
use sha2::Sha256;
use srp::ClientVerifier;

use crate::Error;

pub async fn parse_response(
    res: Result<Response, reqwest::Error>,
) -> Result<plist::Dictionary, Error> {
    let res = res?;
    let status = res.status();
    
    if !status.is_success() {
        return Err(Error::GeneralHttpError {
            url: res.url().to_string(),
            status: status.as_u16(),
            // body: res.text().await?,
        })
    }
    
    let text = res.text().await?;
    let res: plist::Dictionary = plist::from_bytes(text.as_bytes())?;
    let res: plist::Value = res.get("Response").unwrap().to_owned();
    match res {
        plist::Value::Dictionary(dict) => Ok(dict),
        _ => Err(crate::Error::Parse),
    }
}

/// 发一个 GSA（gsa.apple.com/grandslam/GsService2）请求。苹果登录前端会概率性回 503/502 网页
/// （请求没进账号服务：不校验密码、不发验证码），就隔几秒原样重发同一个包，最多 10 次。
/// 以前是界面层整个重跑 plumesign 换 anisette 服务器：重跑要重新开通设备、重走 SRP，
/// 503 落在输完验证码之后那次登录上时还会再发一个验证码，前一个作废
pub(crate) async fn post_gsa(
    client: &reqwest::Client,
    url: &str,
    headers: reqwest::header::HeaderMap,
    body: Vec<u8>,
) -> Result<plist::Dictionary, Error> {
    const MAX_TRIES: u32 = 10;
    const MAX_CONNECT_TRIES: u32 = 3;
    let mut tries = 1;
    loop {
        let res = client
            .post(url)
            .headers(headers.clone())
            .body(body.clone())
            .send()
            .await;
        match parse_response(res).await {
            Err(Error::GeneralHttpError { status, url: u })
                if (status == 503 || status == 502) && tries < MAX_TRIES =>
            {
                log::warn!("Apple 登录服务回 HTTP {status}（第 {tries} 次），稍后自动重试: {u}");
                tokio::time::sleep(std::time::Duration::from_millis(1500 + 500 * tries as u64))
                    .await;
                tries += 1;
            }
            // 连接没建立，请求没到苹果，重发不会重复提交
            Err(Error::Reqwest(e)) if e.is_connect() && tries < MAX_CONNECT_TRIES => {
                log::warn!("连不上 Apple 登录服务（第 {tries} 次），稍后自动重试: {e}");
                tokio::time::sleep(std::time::Duration::from_millis(1000 * tries as u64)).await;
                tries += 1;
            }
            other => return other,
        }
    }
}

pub fn check_error(res: &plist::Dictionary) -> Result<(), Error> {
    let res = match res.get("Status") {
        Some(plist::Value::Dictionary(d)) => d,
        _ => &res,
    };

    if res.get("ec").unwrap().as_signed_integer().unwrap() != 0 {
        return Err(Error::AuthSrpWithMessage(
            res.get("ec").unwrap().as_signed_integer().unwrap().into(),
            res.get("em").unwrap().as_string().unwrap().to_owned(),
        ));
    }

    Ok(())
}

pub fn decrypt_cbc(usr: &ClientVerifier<Sha256>, data: &[u8]) -> Vec<u8> {
    let extra_data_key = create_session_key(usr, "extra data key:");
    let extra_data_iv = create_session_key(usr, "extra data iv:");
    let extra_data_iv = &extra_data_iv[..16];

    cbc::Decryptor::<aes::Aes256>::new_from_slices(&extra_data_key, extra_data_iv)
        .unwrap()
        .decrypt_padded_vec::<Pkcs7>(&data)
        .unwrap()
}

pub fn create_session_key(usr: &ClientVerifier<Sha256>, name: &str) -> Vec<u8> {
    Hmac::<Sha256>::new_from_slice(&usr.key())
        .unwrap()
        .chain_update(name.as_bytes())
        .finalize()
        .into_bytes()
        .to_vec()
}

#[cfg(test)]
mod retry_tests {
    use super::post_gsa;
    use std::io::{Read, Write};
    use std::sync::{Arc, atomic::{AtomicUsize, Ordering}};

    /// 本机假服务器：前 fails 次回 status，之后回正常 plist
    fn serve(fails: usize, status: u16) -> (String, Arc<AtomicUsize>) {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/", l.local_addr().unwrap());
        let hits = Arc::new(AtomicUsize::new(0));
        let h = hits.clone();
        std::thread::spawn(move || {
            for c in l.incoming() {
                let mut c = c.unwrap();
                let mut buf = [0u8; 4096];
                let _ = c.read(&mut buf);
                let n = h.fetch_add(1, Ordering::SeqCst);
                let (code, body) = if n < fails {
                    (status, "<html>busy</html>".to_string())
                } else {
                    (200, "<?xml version=\"1.0\"?><plist version=\"1.0\"><dict><key>Response</key><dict><key>ok</key><true/></dict></dict></plist>".to_string())
                };
                let _ = write!(c, "HTTP/1.1 {code} X\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len());
            }
        });
        (url, hits)
    }

    #[tokio::test]
    async fn retries_503_then_succeeds() {
        let (url, hits) = serve(2, 503);
        let r = post_gsa(&reqwest::Client::new(), &url, Default::default(), b"x".to_vec()).await;
        assert!(r.unwrap().contains_key("ok"));
        assert_eq!(hits.load(Ordering::SeqCst), 3);
    }

    #[tokio::test]
    async fn does_not_retry_403() {
        let (url, hits) = serve(9, 403);
        let r = post_gsa(&reqwest::Client::new(), &url, Default::default(), b"x".to_vec()).await;
        assert!(r.is_err());
        assert_eq!(hits.load(Ordering::SeqCst), 1);
    }
}
