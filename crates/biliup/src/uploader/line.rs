use crate::error::Result;
use crate::uploader::{Uploader, VideoFile, VideoStream};
use futures::{Stream, TryStreamExt};
use reqwest::{Body, RequestBuilder};

use serde::{Deserialize, Serialize};
use serde_json::json;
use std::ffi::OsStr;

use crate::client::StatelessClient;
use crate::error::Kind::Custom;
use crate::uploader::bilibili::{BiliBili, Video};
use crate::uploader::line::upos::Upos;
use std::time::{Duration, Instant};
use tracing::{info, warn};

/// 拉取线路列表（`preupload?r=probe`）的超时。
const PROBE_LIST_TIMEOUT: Duration = Duration::from_secs(15);
/// 单条线路测速的硬上限，避免海外 VPS 半开连接导致 AUTO 选线永久卡死。
const PROBE_LINE_TIMEOUT: Duration = Duration::from_secs(15);
/// 申请上传（`preupload`）的超时。
const PRE_UPLOAD_TIMEOUT: Duration = Duration::from_secs(30);
/// 服务端没有给出 POST 探测体大小时的默认值（MB），对齐 B 站网页端与 Python 版。
const DEFAULT_PROBE_POST_MB: f64 = 0.1;
/// 服务端返回异常或超大 `probe.post` 时的硬上限（MB），防止 `vec![0; N]` 触发 OOM。
const MAX_PROBE_POST_MB: f64 = 16.0;

pub mod upos;

pub struct Parcel {
    line: Bucket,
    video_file: VideoFile,
}

impl Parcel {
    pub async fn upload<F, S, B>(
        self,
        client: StatelessClient,
        limit: usize,
        progress: F,
    ) -> Result<Video>
    where
        F: FnOnce(VideoStream) -> S,
        S: Stream<Item = Result<(B, usize)>>,
        B: Into<Body> + Clone,
    {
        let mut video = match self.line {
            Bucket::Upos(bucket) => {
                let chunk_size = bucket.chunk_size;
                let upos = Upos::from(client, bucket).await?;
                let mut parts = Vec::new();
                let mut uploaded_bytes: u64 = 0;
                let stream = upos
                    .upload_stream(
                        progress(self.video_file.get_stream(chunk_size)?),
                        self.video_file.total_size,
                        limit,
                    )
                    .await?;
                tokio::pin!(stream);
                while let Some((part, size)) = stream.try_next().await? {
                    parts.push(part);
                    uploaded_bytes = uploaded_bytes.saturating_add(size as u64);
                }
                if uploaded_bytes != self.video_file.total_size {
                    return Err(Custom(format!(
                        "UPOS uploaded bytes mismatch before complete (uploaded={} != total={})",
                        uploaded_bytes, self.video_file.total_size
                    )));
                }
                upos.get_ret_video_info(&parts, &self.video_file.filepath)
                    .await?
            }
        };

        if video.title.is_none() {
            video.title = self
                .video_file
                .filepath
                .file_stem()
                .and_then(OsStr::to_str)
                .map(|s| s.to_string())
        };
        Ok(video)
    }
}

#[derive(Deserialize, Serialize, Debug)]
pub struct Probe {
    #[serde(rename = "OK")]
    ok: u8,
    #[serde(default, deserialize_with = "deserialize_probe_lines")]
    lines: Vec<Line>,
    #[serde(default)]
    probe: serde_json::Value,
}

fn deserialize_probe_lines<'de, D>(deserializer: D) -> std::result::Result<Vec<Line>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let raw_lines: Vec<serde_json::Value> = Vec::deserialize(deserializer)?;
    let mut lines = Vec::with_capacity(raw_lines.len());
    for raw in raw_lines {
        match serde_json::from_value::<Line>(raw) {
            Ok(line) => lines.push(line),
            Err(err) => {
                warn!("跳过无法解析的探测线路条目: {err}");
            }
        }
    }
    Ok(lines)
}

impl Probe {
    pub async fn probe(client: &reqwest::Client) -> Result<Line> {
        Self::probe_from_url(
            client,
            "https://member.bilibili.com/preupload?r=probe",
            PROBE_LINE_TIMEOUT,
        )
        .await
    }

    async fn probe_from_url(
        client: &reqwest::Client,
        url: &str,
        per_line_timeout: Duration,
    ) -> Result<Line> {
        let res: Self = client
            .get(url)
            .timeout(PROBE_LIST_TIMEOUT)
            .send()
            .await?
            .error_for_status()?
            .json()
            .await?;
        if res.ok != 1 {
            return Err(Custom(format!(
                "上传线路探测接口返回异常状态: OK={}",
                res.ok
            )));
        }
        Self::select_line(client, &res.probe, res.lines, per_line_timeout).await
    }

    async fn select_line(
        client: &reqwest::Client,
        probe: &serde_json::Value,
        lines: Vec<Line>,
        per_line_timeout: Duration,
    ) -> Result<Line> {
        let mut choice_line: Line = Default::default();
        for mut line in lines {
            if line.os != Uploader::Upos {
                warn!("跳过不支持的上传线路存储类型 {:?}: {}", line.os, line.query);
                continue;
            }
            let instant = Instant::now();
            let request = Probe::ping(probe, &probe_url(&line.probe_url), client)
                .timeout(per_line_timeout)
                .send();
            // 请求级超时之外再套一层 tokio::time::timeout，确保 DNS/TLS 阶段也受同一上限约束
            match tokio::time::timeout(per_line_timeout, request).await {
                Ok(Ok(resp)) if resp.status().is_success() => {
                    line.cost = instant.elapsed().as_millis();
                    info!("{}: {}", line.query, line.cost);
                    if choice_line.cost > line.cost {
                        choice_line = line;
                    }
                }
                Ok(Ok(resp)) => {
                    warn!("probe {} returned status {}", line.query, resp.status());
                }
                Ok(Err(err)) => {
                    warn!("probe {} failed: {}", line.query, err);
                }
                Err(_) => {
                    warn!(
                        "probe {} timed out after {:?}, skipping",
                        line.query, per_line_timeout
                    );
                }
            }
        }
        if choice_line.cost == u128::MAX {
            return Err(Custom("All upload lines probe failed".to_string()));
        }
        Ok(choice_line)
    }

    fn ping(probe: &serde_json::Value, url: &str, client: &reqwest::Client) -> RequestBuilder {
        if !probe["get"].is_null() {
            client.get(url)
        } else {
            client.post(url).body(vec![0; probe_post_bytes(probe)])
        }
    }
}

/// B 站返回的 `probe_url` 形如 `//host/OK`，需要补上 https；已带协议的地址原样使用。
fn probe_url(probe_url: &str) -> String {
    if probe_url.starts_with("http://") || probe_url.starts_with("https://") {
        probe_url.to_string()
    } else {
        format!("https:{probe_url}")
    }
}

/// POST 探测体大小：以服务端 `probe.post`（单位 MB）为准，缺省 0.1 MB，上限 16 MB 防 OOM。
fn probe_post_bytes(probe: &serde_json::Value) -> usize {
    let mb = probe["post"]
        .as_f64()
        .filter(|mb| mb.is_finite() && *mb > 0.0)
        .unwrap_or(DEFAULT_PROBE_POST_MB)
        .min(MAX_PROBE_POST_MB);
    (mb * 1024.0 * 1024.0) as usize
}

enum Bucket {
    Upos(upos::Bucket),
}

#[derive(Deserialize, Serialize, Debug, Clone)]
pub struct Line {
    os: Uploader,
    probe_url: String,
    query: String,
    #[serde(skip)]
    cost: u128,
}

impl Line {
    pub async fn pre_upload(&self, bili: &BiliBili, video_file: VideoFile) -> Result<Parcel> {
        if self.os != Uploader::Upos {
            return Err(Custom(format!("不支持的上传线路存储类型: {:?}", self.os)));
        }
        let total_size = video_file.total_size;
        let file_name = video_file.file_name.clone();
        let profile = "ugcupos/bup";
        let params = json!({
            "r": self.os,
            "profile": profile,
            "ssl": 0,
            "version": "2.14.0",
            "build": 2140000,
            "name": file_name,
            "size": total_size,
        });
        info!("pre_upload: {}", params);
        let response = bili
            .client
            .get(format!(
                "https://member.bilibili.com/preupload?{}",
                self.query
            ))
            .query(&params)
            .timeout(PRE_UPLOAD_TIMEOUT)
            .send()
            .await?;
        if !response.status().is_success() {
            return Err(Custom(format!(
                "Failed to pre_upload from {}",
                response.text().await?
            )));
        }
        Ok(Parcel {
            line: Bucket::Upos(response.json().await?),
            video_file,
        })
    }
}

impl Default for Line {
    fn default() -> Self {
        Line {
            cost: u128::MAX,
            ..bldsa()
        }
    }
}

fn upos_line(query: &str, probe_url: &str) -> Line {
    Line {
        os: Uploader::Upos,
        query: query.into(),
        probe_url: probe_url.into(),
        cost: 0,
    }
}

/// B站自建DSA
pub fn bldsa() -> Line {
    upos_line(
        "zone=cs&upcdn=bldsa&probe_version=20221109",
        "//upos-cs-upcdnbldsa.bilivideo.com/OK",
    )
}

/// B站自建DSA (cn)
pub fn cnbldsa() -> Line {
    upos_line(
        "zone=cs&upcdn=cnbldsa&probe_version=20221109",
        "//upos-cs-upcdnbldsa.bilivideo.cn/OK",
    )
}

/// B站自建DSA (anitama.cn)
pub fn andsa() -> Line {
    upos_line(
        "zone=cs&upcdn=andsa&probe_version=20221109",
        "//c3350892csdsa.anitama.cn/OK",
    )
}

/// B站自建DSA (anitama.net)
pub fn atdsa() -> Line {
    upos_line(
        "zone=cs&upcdn=atdsa&probe_version=20221109",
        "//c3350892csdsa.anitama.net/OK",
    )
}

/// 百度云
pub fn bda2() -> Line {
    upos_line(
        "probe_version=20221109&upcdn=bda2&zone=cs",
        "//upos-cs-upcdnbda2.bilivideo.com/OK",
    )
}

/// 百度云 (cn)
pub fn cnbd() -> Line {
    upos_line(
        "probe_version=20221109&upcdn=cnbd&zone=cs",
        "//upos-cs-upcdnbd.bilivideo.cn/OK",
    )
}

/// 百度云 (anitama.cn)
pub fn anbd() -> Line {
    upos_line(
        "probe_version=20221109&upcdn=anbd&zone=cs",
        "//c3350892csbd.anitama.cn/OK",
    )
}

/// 百度云 (anitama.net)
pub fn atbd() -> Line {
    upos_line(
        "probe_version=20221109&upcdn=atbd&zone=cs",
        "//c3350892csbd.anitama.net/OK",
    )
}

/// 网宿（向后兼容保留）
pub fn ws() -> Line {
    upos_line(
        "probe_version=20221109&upcdn=ws&zone=cs",
        "//upos-cs-upcdnws.bilivideo.com/OK",
    )
}

/// 七牛（向后兼容保留）
pub fn qn() -> Line {
    upos_line(
        "probe_version=20221109&upcdn=qn&zone=cs",
        "//upos-cs-upcdnqn.bilivideo.com/OK",
    )
}

/// 腾讯云EO
pub fn tx() -> Line {
    upos_line(
        "zone=cs&upcdn=tx&probe_version=20221109",
        "//upos-cs-upcdntx.bilivideo.com/OK",
    )
}

/// 腾讯云EO (cn)
pub fn cntx() -> Line {
    upos_line(
        "zone=cs&upcdn=cntx&probe_version=20221109",
        "//upos-cs-upcdntx.bilivideo.cn/OK",
    )
}

/// 腾讯云EO (anitama.cn)
pub fn antx() -> Line {
    upos_line(
        "zone=cs&upcdn=antx&probe_version=20221109",
        "//c3350892cstx.anitama.cn/OK",
    )
}

/// 腾讯云EO (anitama.net)
pub fn attx() -> Line {
    upos_line(
        "zone=cs&upcdn=attx&probe_version=20221109",
        "//c3350892cstx.anitama.net/OK",
    )
}

/// 腾讯云EO海外
pub fn txa() -> Line {
    upos_line(
        "zone=cs&upcdn=txa&probe_version=20221109",
        "//upos-cs-upcdntxa.bilivideo.com/OK",
    )
}

/// 百度云海外（向后兼容保留）
pub fn bda() -> Line {
    upos_line(
        "zone=cs&upcdn=bda&probe_version=20221109",
        "//upos-cs-upcdnbda.bilivideo.com/OK",
    )
}

/// 阿里云海外
pub fn alia() -> Line {
    upos_line(
        "zone=cs&upcdn=alia&probe_version=20221109",
        "//upos-cs-upcdnalia.bilivideo.com/OK",
    )
}

/// B站自建 (estx)
pub fn estx() -> Line {
    upos_line(
        "probe_version=20250923&upcdn=estx&zone=cs",
        "//e17962d5cstx.esheep.com/OK",
    )
}

/// B站自建 (akbd)
pub fn akbd() -> Line {
    upos_line(
        "probe_version=20250923&upcdn=akbd&zone=cs",
        "//bb27c891csbd.aikobo.cn/OK",
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    #[test]
    fn probe_post_bytes_respects_default_value_and_upper_bound() {
        assert_eq!(
            probe_post_bytes(&json!({})),
            (0.1 * 1024.0 * 1024.0) as usize
        );
        assert_eq!(
            probe_post_bytes(&json!({"post": 0.5})),
            (0.5 * 1024.0 * 1024.0) as usize
        );
        assert_eq!(
            probe_post_bytes(&json!({"post": -1.0})),
            (0.1 * 1024.0 * 1024.0) as usize
        );
        assert_eq!(
            probe_post_bytes(&json!({"post": 999.0})),
            (16.0 * 1024.0 * 1024.0) as usize
        );
    }

    #[test]
    fn probe_url_preserves_scheme_or_adds_https() {
        assert_eq!(
            probe_url("//upos-cs-upcdnbda2.bilivideo.com/OK"),
            "https://upos-cs-upcdnbda2.bilivideo.com/OK"
        );
        assert_eq!(
            probe_url("http://127.0.0.1:8080/OK"),
            "http://127.0.0.1:8080/OK"
        );
        assert_eq!(
            probe_url("https://example.com/OK"),
            "https://example.com/OK"
        );
    }

    #[test]
    fn deserialize_probe_skips_malformed_entries_and_accepts_unknown_os() {
        let probe: Probe = serde_json::from_value(json!({
            "OK": 1,
            "lines": [
                {"os": "upos", "probe_url": "//ok.example/OK", "query": "upcdn=bldsa"},
                {"os": "future_cdn", "probe_url": "//future.example/OK", "query": "upcdn=future"},
                {"broken": true}
            ],
            "probe": {"post": 0.1}
        }))
        .unwrap();
        assert_eq!(probe.lines.len(), 2);
        assert_eq!(probe.lines[0].os, Uploader::Upos);
        assert_eq!(probe.lines[1].os, Uploader::Unsupported);
    }

    #[tokio::test]
    async fn select_line_skips_hanging_and_unsupported_lines() {
        // 1. 半开连接（accept 后永不回包）
        let hang_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let hang_addr = hang_listener.local_addr().unwrap();
        let hang_task = tokio::spawn(async move {
            let mut held = Vec::new();
            while let Ok((sock, _)) = hang_listener.accept().await {
                held.push(sock);
            }
        });

        // 2. 正常响应 200 的本地 HTTP 探测节点
        let ok_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let ok_addr = ok_listener.local_addr().unwrap();
        let ok_task = tokio::spawn(async move {
            while let Ok((mut sock, _)) = ok_listener.accept().await {
                tokio::spawn(async move {
                    let mut buf = [0u8; 1024];
                    let _ = sock.read(&mut buf).await;
                    let _ = sock
                        .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK")
                        .await;
                });
            }
        });

        let client = reqwest::Client::builder().no_proxy().build().unwrap();
        let lines = vec![
            Line {
                os: Uploader::Unsupported,
                probe_url: format!("http://{ok_addr}/OK"),
                query: "upcdn=unsupported".into(),
                cost: 0,
            },
            Line {
                os: Uploader::Upos,
                probe_url: format!("http://{hang_addr}/OK"),
                query: "upcdn=hanging".into(),
                cost: 0,
            },
            Line {
                os: Uploader::Upos,
                probe_url: format!("http://{ok_addr}/OK"),
                query: "upcdn=fast_ok".into(),
                cost: 0,
            },
        ];

        let started = Instant::now();
        let selected = Probe::select_line(
            &client,
            &json!({"get": {}}),
            lines,
            Duration::from_millis(250),
        )
        .await
        .expect("should skip hanging line and select healthy line");
        assert_eq!(selected.query, "upcdn=fast_ok");
        assert!(
            started.elapsed() < Duration::from_secs(5),
            "hanging line must be bounded by per_line_timeout"
        );

        hang_task.abort();
        ok_task.abort();
    }
}
