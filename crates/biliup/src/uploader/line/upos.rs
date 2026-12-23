use crate::error::{Kind, Result};
use futures::Stream;
use futures::StreamExt;

use reqwest::header::CONTENT_LENGTH;
use reqwest::{Body, header};

use serde::{Deserialize, Serialize};
use serde_json::json;
use std::ffi::OsStr;
use std::path::Path;
use std::time::Duration;

use crate::client::StatelessClient;
use crate::retry;
use crate::uploader::bilibili::Video;

pub struct Upos {
    client: StatelessClient,
    bucket: Bucket,
    url: String,
    upload_id: String,
}

/// 单个分片 PUT 的超时：10 MiB 及以下为 240 秒，更大的分片按比例延长，
/// 所需的最低上传速度与 10 MiB 分片相同。
fn chunk_timeout(chunk_size: usize) -> Duration {
    const BASE_SECS: u64 = 240;
    const BASE_CHUNK: u64 = 10 * 1024 * 1024;
    let secs = (chunk_size as u64)
        .saturating_mul(BASE_SECS)
        .div_ceil(BASE_CHUNK);
    Duration::from_secs(secs.max(BASE_SECS))
}

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct Bucket {
    pub chunk_size: usize,
    auth: String,
    endpoint: String,
    biz_id: usize,
    upos_uri: String,
}

#[derive(Serialize, Deserialize, Debug)]
#[serde(rename_all = "camelCase")]
pub struct Protocol<'a> {
    upload_id: &'a str,
    chunks: usize,
    total: u64,
    chunk: usize,
    size: usize,
    part_number: usize,
    start: u64,
    end: u64,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct UposPart {
    pub(crate) part_number: usize,
    e_tag: String,
}

impl Upos {
    pub async fn from(client: StatelessClient, bucket: Bucket) -> Result<Self> {
        if bucket.chunk_size == 0 {
            return Err(Kind::Custom(
                "UPOS chunk_size must be greater than zero".into(),
            ));
        }
        let url = format!(
            "https:{}/{}",
            bucket.endpoint,
            bucket.upos_uri.replace("upos://", "")
        ); // 视频上传路径
        let upload_id: serde_json::Value = client
            .client_with_middleware
            .post(format!("{url}?uploads&output=json"))
            .header("X-Upos-Auth", header::HeaderValue::from_str(&bucket.auth)?)
            .timeout(Duration::from_secs(60))
            .send()
            .await?
            .json()
            .await?;
        let upload_id = upload_id
            .get("upload_id")
            .and_then(|s| s.as_str())
            .ok_or_else(|| Kind::Custom(upload_id.to_string()))?
            .into();
        Ok(Upos {
            client,
            bucket,
            url,
            upload_id,
        })
    }

    pub(crate) async fn upload_stream<'a, F, B>(
        &'a self,
        stream: F,
        total_size: u64,
        limit: usize,
    ) -> Result<impl Stream<Item = Result<(UposPart, usize)>> + 'a>
    where
        F: Stream<Item = Result<(B, usize)>> + 'a,
        B: Into<Body> + Clone + 'a,
    {
        let chunk_size = self.bucket.chunk_size;
        if chunk_size == 0 {
            return Err(Kind::Custom(
                "UPOS chunk_size must be greater than zero".into(),
            ));
        }
        let chunks_num = total_size.div_ceil(chunk_size as u64) as usize;
        let client = &self.client.client;
        let url = &self.url;
        let upload_id = &*self.upload_id;
        let stream = stream
            .enumerate()
            .map(Some)
            .chain(futures::stream::once(std::future::ready(None)))
            .scan((0u64, false), move |(next_offset, failed), item| {
                if *failed {
                    return std::future::ready(None);
                }
                let Some((i, chunk)) = item else {
                    if *next_offset != total_size {
                        *failed = true;
                        return std::future::ready(Some(Err(Kind::Custom(format!(
                            "UPOS stream ended before declared total_size (uploaded={} < total={})",
                            *next_offset, total_size
                        )))));
                    }
                    return std::future::ready(None);
                };
                let prepared = match chunk {
                    Ok((chunk, len)) => {
                        if len == 0 {
                            *failed = true;
                            Err(Kind::Custom(
                                "UPOS stream chunk size must be greater than zero".into(),
                            ))
                        } else {
                            match next_offset.checked_add(len as u64) {
                                Some(end) if end <= total_size => {
                                    let start = *next_offset;
                                    *next_offset = end;
                                    Ok((i, start, end, chunk, len))
                                }
                                Some(end) => {
                                    *failed = true;
                                    Err(Kind::Custom(format!(
                                        "UPOS stream chunk {} exceeds declared total_size (end={} > total={})",
                                        i + 1,
                                        end,
                                        total_size
                                    )))
                                }
                                None => {
                                    *failed = true;
                                    Err(Kind::Custom("UPOS stream byte offset overflow".into()))
                                }
                            }
                        }
                    }
                    Err(err) => {
                        *failed = true;
                        Err(err)
                    }
                };
                std::future::ready(Some(prepared))
            })
            .map(move |prepared| async move {
                let (i, start, end, chunk, len) = prepared?;
                let timeout = chunk_timeout(len.max(chunk_size));
                let params = Protocol {
                    upload_id,
                    chunks: chunks_num.max(i + 1),
                    total: total_size,
                    chunk: i,
                    size: len,
                    part_number: i + 1,
                    start,
                    end,
                };
                retry(|| async {
                    let response = client
                        .put(url)
                        .header(
                            "X-Upos-Auth",
                            header::HeaderValue::from_str(&self.bucket.auth)?,
                        )
                        .query(&params)
                        .timeout(timeout)
                        .header(CONTENT_LENGTH, len)
                        .body(chunk.clone())
                        .send()
                        .await?;
                    response.error_for_status()?;
                    Ok::<_, Kind>(())
                })
                .await?;

                Ok::<_, Kind>((
                    UposPart {
                        part_number: params.chunk + 1,
                        e_tag: "etag".to_string(),
                    },
                    len,
                ))
            })
            // `buffer_unordered(0)` 永远不拉取分块，limit=0 按 1 处理防止无声挂死
            .buffer_unordered(limit.max(1));
        Ok(stream)
    }

    pub(crate) async fn get_ret_video_info(
        &self,
        parts: &[UposPart],
        path: &Path,
    ) -> Result<Video> {
        let parts = sorted_parts(parts)?;
        let value = json!({
            "name": path.file_name().and_then(OsStr::to_str),
            "uploadId": self.upload_id,
            "biz_id": self.bucket.biz_id,
            "output": "json",
            "profile": "ugcupos/bup"
        });
        let res: serde_json::Value = self
            .client
            .client_with_middleware
            .post(&self.url)
            .header(
                "X-Upos-Auth",
                header::HeaderValue::from_str(&self.bucket.auth)?,
            )
            .query(&value)
            .json(&json!({ "parts": parts }))
            .timeout(Duration::from_secs(60))
            .send()
            .await?
            .error_for_status()?
            .json()
            .await?;
        if res["OK"] != 1 {
            return Err(Kind::Custom(res.to_string()));
        }
        uploaded_video(&self.bucket.upos_uri)
    }
}

fn uploaded_video(upos_uri: &str) -> Result<Video> {
    let filename = Path::new(upos_uri)
        .file_stem()
        .and_then(OsStr::to_str)
        .filter(|filename| !filename.is_empty())
        .ok_or_else(|| Kind::Custom("UPOS response contains no video filename".into()))?;
    Ok(Video {
        title: None,
        filename: filename.to_string(),
        desc: "".into(),
    })
}

fn sorted_parts(parts: &[UposPart]) -> Result<Vec<UposPart>> {
    let mut parts = parts.to_vec();
    parts.sort_by_key(|part| part.part_number);
    for (index, part) in parts.iter().enumerate() {
        if part.part_number != index + 1 {
            return Err(Kind::Custom(format!(
                "UPOS parts 不连续：期望 partNumber={}，实际={}",
                index + 1,
                part.part_number
            )));
        }
    }
    Ok(parts)
}

#[cfg(test)]
mod tests {
    use super::{Bucket, Upos, UposPart, chunk_timeout, sorted_parts, uploaded_video};
    use crate::client::StatelessClient;
    use crate::error::Kind;
    use bytes::Bytes;
    use futures::TryStreamExt;
    use std::time::Duration;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    async fn fake_upos() -> (Upos, tokio::task::JoinHandle<()>) {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            while let Ok((mut sock, _)) = listener.accept().await {
                tokio::spawn(async move {
                    let mut buf = [0u8; 4096];
                    let _ = sock.read(&mut buf).await;
                    let _ = sock
                        .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                        .await;
                });
            }
        });
        let client = reqwest::Client::builder().no_proxy().build().unwrap();
        let client_with_middleware = reqwest_middleware::ClientBuilder::new(client.clone()).build();
        let upos = Upos {
            client: StatelessClient {
                client,
                client_with_middleware,
                headers: reqwest::header::HeaderMap::new(),
            },
            bucket: Bucket {
                chunk_size: 4,
                auth: "auth".into(),
                endpoint: format!("//{addr}"),
                biz_id: 1,
                upos_uri: "upos://bucket/file.mp4".into(),
            },
            url: format!("http://{addr}/bucket/file.mp4"),
            upload_id: "upload-id".into(),
        };
        (upos, server)
    }

    #[test]
    fn chunk_timeout_scales_above_ten_mib() {
        assert_eq!(chunk_timeout(4 * 1024 * 1024), Duration::from_secs(240));
        assert_eq!(chunk_timeout(10 * 1024 * 1024), Duration::from_secs(240));
        assert_eq!(chunk_timeout(100 * 1024 * 1024), Duration::from_secs(2400));
        assert_eq!(chunk_timeout(100_000_000), Duration::from_secs(2289));
    }

    #[test]
    fn complete_parts_are_sorted_and_contiguous() {
        let part = |n| UposPart {
            part_number: n,
            e_tag: "etag".into(),
        };
        let parts = sorted_parts(&[part(3), part(1), part(2)]).unwrap();
        assert_eq!(
            parts.into_iter().map(|p| p.part_number).collect::<Vec<_>>(),
            vec![1, 2, 3]
        );
        assert!(sorted_parts(&[part(1), part(3)]).is_err());
        assert!(sorted_parts(&[part(1), part(1)]).is_err());
    }

    #[test]
    fn uploaded_video_rejects_empty_uri() {
        assert_eq!(
            uploaded_video("upos://bucket/my_key.mp4").unwrap().filename,
            "my_key"
        );
        assert!(uploaded_video("").is_err());
    }

    #[tokio::test]
    async fn zero_chunk_size_is_rejected_before_requesting_upload_id() {
        let bucket = Bucket {
            chunk_size: 0,
            auth: "auth".into(),
            endpoint: "//127.0.0.1:1".into(),
            biz_id: 1,
            upos_uri: "upos://bucket/file.mp4".into(),
        };
        let error = Upos::from(StatelessClient::default(), bucket)
            .await
            .err()
            .unwrap();
        assert!(error.to_string().contains("chunk_size"));
    }

    #[tokio::test]
    async fn zero_concurrency_limit_and_invalid_chunks_are_handled() {
        let (upos, server) = fake_upos().await;
        let chunks = vec![
            Ok::<_, Kind>((Bytes::from_static(b"abcd"), 4)),
            Ok((Bytes::from_static(b"ef"), 2)),
        ];
        let uploaded = tokio::time::timeout(Duration::from_secs(10), async {
            upos.upload_stream(futures::stream::iter(chunks), 6, 0)
                .await?
                .try_collect::<Vec<_>>()
                .await
        })
        .await
        .expect("upload with limit 0 must not hang")
        .unwrap();
        let mut numbers: Vec<_> = uploaded
            .iter()
            .map(|(part, len)| (part.part_number, *len))
            .collect();
        numbers.sort();
        assert_eq!(numbers, [(1, 4), (2, 2)]);

        let zero_err = upos
            .upload_stream(
                futures::stream::iter([Ok::<_, Kind>((Bytes::new(), 0))]),
                4,
                2,
            )
            .await
            .unwrap()
            .try_collect::<Vec<_>>()
            .await
            .unwrap_err();
        assert!(zero_err.to_string().contains("greater than zero"));

        let overflow_err = upos
            .upload_stream(
                futures::stream::iter([
                    Ok::<_, Kind>((Bytes::from_static(b"abcd"), 4)),
                    Ok((Bytes::from_static(b"efg"), 3)),
                ]),
                6,
                2,
            )
            .await
            .unwrap()
            .try_collect::<Vec<_>>()
            .await
            .unwrap_err();
        assert!(overflow_err.to_string().contains("exceeds declared total_size"));

        let undersize_err = upos
            .upload_stream(
                futures::stream::iter([Ok::<_, Kind>((Bytes::from_static(b"abcd"), 4))]),
                6,
                2,
            )
            .await
            .unwrap()
            .try_collect::<Vec<_>>()
            .await
            .unwrap_err();
        assert!(
            undersize_err
                .to_string()
                .contains("ended before declared total_size")
        );

        let empty_undersize_err = upos
            .upload_stream(
                futures::stream::iter(std::iter::empty::<Result<(Bytes, usize), Kind>>()),
                6,
                2,
            )
            .await
            .unwrap()
            .try_collect::<Vec<_>>()
            .await
            .unwrap_err();
        assert!(
            empty_undersize_err
                .to_string()
                .contains("ended before declared total_size")
        );
        server.abort();
    }
}
